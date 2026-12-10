"""Collated BOM exporter plugin for InvenTree.

Adds a "Collated BOM Exporter" option to the standard BOM export dialog. Where
the built-in exporter lists the same part once per sub-assembly it appears in,
this one rolls every occurrence of a part into a single line with a true total
quantity for building one of the top-level assembly. Quantities are multiplied
down through the BOM tree, so a screw used four times inside a sub-assembly that
is itself used twice comes out as eight.

If stock data is included, each line also shows current stock, the shortfall and
whether there is enough on hand. If pricing is included, each line shows the
supplier and four costs: whole build min/max (full quantity, ignores stock) and
to buy min/max (shortfall only, rounded up to the supplier pack / minimum order
size: need 5, sold in packs of 10 -> order 10). Totals sit at the bottom.

Requires InvenTree 0.17.0 or newer (the data export plugin framework).
"""

from collections import OrderedDict
from decimal import Decimal, InvalidOperation

from django.http import HttpResponse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

import rest_framework.serializers as serializers

from InvenTree.helpers import normalize
from part.models import BomItem, Part
from part.serializers import BomItemSerializer
from plugin import InvenTreePlugin
from plugin.mixins import (
    DataExportMixin, ScheduleMixin, SettingsMixin, UrlsMixin,
)

try:
    # UserInterfaceMixin adds the part-page panel/button. Available on newer
    # InvenTree; guarded so the plugin still loads if it is absent. The
    # fallback is an EMPTY class (never `object`) to keep a valid MRO.
    from plugin.mixins import UserInterfaceMixin
    _HAS_UI_MIXIN = True
except Exception:  # pragma: no cover
    class UserInterfaceMixin:  # type: ignore
        """No-op fallback when this InvenTree has no UI mixin."""

    _HAS_UI_MIXIN = False


ZERO = Decimal(0)
ONE = Decimal(1)


def _dec(value, default=ZERO):
    """Coerce anything to a Decimal without ever raising."""
    if value is None:
        return default
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return default


def _round_up_to_pack(quantity, pack_size):
    """Round quantity up to the next whole multiple of pack_size.

    A pack_size of 10 with a need of 5 gives 10; a need of 11 gives 20. A
    pack_size of 1 (or missing) rounds up to the next whole unit.
    """
    quantity = _dec(quantity)
    pack_size = _dec(pack_size, ONE)

    if quantity <= ZERO:
        return ZERO
    if pack_size <= ZERO:
        pack_size = ONE

    packs = (quantity / pack_size).to_integral_value(rounding="ROUND_CEILING")
    return packs * pack_size


# The four per-part costs, and the columns/totals that carry them.
PRICE_TOTAL_COLUMNS = (
    ('build_min', _('Whole Build Min')),
    ('build_max', _('Whole Build Max')),
    ('buy_min', _('To Buy Min')),
    ('buy_max', _('To Buy Max')),
)
PRICE_TOTAL_KEYS = tuple(key for key, _label in PRICE_TOTAL_COLUMNS)
MONEY_KEYS = ('price_min', 'price_max', 'supplier_price') + PRICE_TOTAL_KEYS


def _price_pair(price_min, price_max):
    """(lowest, highest) unit price, or (None, None) when neither is usable.

    A part with only one price recorded uses it for both, so it still counts
    towards every total. Zero or negative prices are treated as missing.
    """
    def usable(value):
        value = _dec(value, default=None)
        return value if value is not None and value > ZERO else None

    low, high = usable(price_min), usable(price_max)
    if low is None and high is None:
        return None, None
    low = low if low is not None else high
    high = high if high is not None else low
    return min(low, high), max(low, high)


class CollatedBomOptionsSerializer(serializers.Serializer):
    """User-facing options shown in the BOM export dialog."""

    components_only = serializers.BooleanField(
        default=True,
        label=_('Components only'),
        help_text=_(
            'Exclude sub-assembly lines, keep only the parts you pull from the '
            'shelf. Sub-assembly quantities are still rolled into their parts.'
        ),
    )

    export_levels = serializers.IntegerField(
        default=0,
        label=_('Levels'),
        help_text=_('How many levels deep to explode. Zero means all levels.'),
        min_value=0,
    )

    export_stock_data = serializers.BooleanField(
        default=True,
        label=_('Stock data'),
        help_text=_('Include current stock, shortfall and a buildable flag.'),
    )

    export_pricing = serializers.BooleanField(
        default=True,
        label=_('Pricing'),
        help_text=_(
            'Include supplier, order quantity and four costs per part: whole '
            'build min/max (ignores stock) and to buy min/max (uses current '
            'stock), plus a grand total row.'
        ),
    )

    round_to_packs = serializers.BooleanField(
        default=True,
        label=_('Round up to pack size'),
        help_text=_(
            'Round the order quantity up to the supplier pack / minimum order '
            'size where it is recorded against the part.'
        ),
    )


class CollatedBomExporterPlugin(
    DataExportMixin, UrlsMixin, SettingsMixin, ScheduleMixin,
    UserInterfaceMixin, InvenTreePlugin
):
    """Export a BOM with identical parts collated into one line each."""

    # Refresh DigiKey lead times automatically in the background (worker), so
    # nobody has to run the test/apply pages by hand.
    SCHEDULED_TASKS = {
        'digikey_leadtimes': {
            'func': 'update_digikey_lead_times',
            'schedule': 'D',  # daily
        },
    }

    # DigiKey API settings. The user enters these in the plugin settings inside
    # InvenTree; the secret is protected so it is never shown back.
    SETTINGS = {
        'DIGIKEY_CLIENT_ID': {
            'name': 'DigiKey Client ID',
            'description': 'Client ID from your DigiKey developer app '
                           '(Product Information API).',
            'default': '',
        },
        'DIGIKEY_CLIENT_SECRET': {
            'name': 'DigiKey Client Secret',
            'description': 'Client Secret from your DigiKey developer app. '
                           'Stored securely; never shown back.',
            'default': '',
            'protected': True,
        },
        'DIGIKEY_LOCALE_SITE': {
            'name': 'DigiKey locale site',
            'description': 'Country site for availability/lead times (e.g. AU).',
            'default': 'AU',
        },
        'DIGIKEY_INSTOCK_LEAD_DAYS': {
            'name': 'DigiKey in-stock shipping days',
            'description': 'Lead time to use when DigiKey has the part in stock '
                           '(their delivery time to you). Out-of-stock parts use '
                           'the manufacturer lead weeks instead.',
            'default': '7',
            'validator': int,
        },
        'SUPPLIER_LEAD_DEFAULTS': {
            'name': 'Supplier default lead times',
            'description': 'Fallback lead time (days) per supplier, one per line '
                           'as "Supplier name = days" (e.g. "Treotham = 10"). '
                           'Used when a part has no lead time of its own.',
            'default': '',
        },
        'DIGIKEY_LAST_RUN': {
            'name': 'DigiKey last refreshed',
            'description': 'When the DigiKey lead times were last auto-refreshed '
                           '(set automatically).',
            'default': 'never',
        },
    }

    NAME = 'Collated BOM Exporter'
    SLUG = 'collated-bom-exporter'
    TITLE = _('Collated BOM Exporter')
    DESCRIPTION = _(
        'Exports a BOM with duplicate parts collated across sub-assemblies into '
        'a single line each, with true total quantities, a stock check and '
        'pack-rounded order pricing.'
    )
    VERSION = '0.9.0'
    AUTHOR = _('Contour3D')

    ExportOptionsSerializer = CollatedBomOptionsSerializer

    def supports_export(self, model_class: type, user, *args, **kwargs) -> bool:
        """Offer this exporter only for BOM data."""
        return (
            model_class == BomItem
            and kwargs.get('serializer_class') == BomItemSerializer
        )

    def generate_filename(self, model_class, export_format: str) -> str:
        """Name the output file."""
        date = timezone.now().date().isoformat()
        return f'InvenTree_Collated_BOM_{date}.{export_format}'

    def prefetch_queryset(self, queryset):
        """Reduce query count when walking the tree."""
        return queryset.prefetch_related('sub_part')

    def export_data(
        self, queryset, serializer_class, headers, context, output, **kwargs
    ):
        """Walk the BOM tree, collate by part, and return one row per part."""
        self.serializer_class = serializer_class

        # Cache the chosen options for use here and in update_headers.
        self.components_only = context.get('components_only', True)
        self.export_levels = context.get('export_levels', 0)
        self.export_stock_data = context.get('export_stock_data', True)
        self.export_pricing = context.get('export_pricing', True)
        self.round_to_packs = context.get('round_to_packs', True)

        rows, totals = self._collate_rows(self.prefetch_queryset(queryset))

        # Grand total row at the bottom.
        if self.export_pricing:
            total_row = {key: '' for key in headers.keys()}
            total_row['part'] = str(_('TOTAL'))
            for key in PRICE_TOTAL_KEYS:
                total_row[key] = normalize(totals[key])
            rows.append(total_row)

        return rows

    def _collate_rows(self, top_items, multiplier=ONE):
        """Collate the BOM tree under the given top-level items.

        Returns (rows, totals) where rows is the finalised list of dicts
        (without the TOTAL row) and totals holds the four price totals
        (PRICE_TOTAL_KEYS) plus 'missing_price', the count of parts with no
        price at all. Shared by the export dialog and the styled
        download so both produce identical numbers.

        `multiplier` scales every quantity, so a Build Order for 3 units
        exports the parts needed for all 3.
        """
        # part id -> collated row
        self.collated: "OrderedDict[int, dict]" = OrderedDict()

        for bom_item in top_items:
            self._process(bom_item, level=1, multiplier=_dec(multiplier, ONE))

        rows = list(self.collated.values())
        totals = {key: ZERO for key in PRICE_TOTAL_KEYS}
        totals['missing_price'] = 0

        # Finalise derived fields now that totals are complete.
        for row in rows:
            total = _dec(row['_total'])
            row['total_quantity'] = normalize(total)
            row['bom_level'] = row['_level']

            available = row.get('_available')
            short = None
            if available is not None:
                short = total - _dec(available)
                if short < ZERO:
                    short = ZERO

            if self.export_stock_data:
                if available is None:
                    row['available_stock'] = ''
                    row['shortfall'] = ''
                    row['buildable'] = ''
                else:
                    row['available_stock'] = normalize(_dec(available))
                    row['shortfall'] = normalize(short) if short > ZERO else 0
                    row['buildable'] = _('No') if short > ZERO else _('Yes')

            if self.export_pricing:
                # Order the shortfall where we know stock, otherwise the whole
                # requirement. Round up to the pack size if asked.
                need = short if short is not None else total
                pack = _dec(row.get('_pack'), ONE) if self.round_to_packs else ONE
                order_qty = (
                    _round_up_to_pack(need, pack)
                    if self.round_to_packs
                    else need
                )

                row['supplier'] = row.get('_supplier', '')
                row['supplier_sku'] = row.get('_sku', '')
                row['mpn'] = row.get('_mpn', '')
                row['pack_size'] = normalize(pack)
                row['order_quantity'] = normalize(order_qty)
                row['supplier_link'] = row.get('_supplier_link', '')

                row['price_updated'] = row.get('_price_updated', '')

                stored = row.get('_supplier_price')
                row['supplier_price'] = (
                    normalize(_dec(stored)) if stored is not None else ''
                )

                pmin = row.get('_price_min')
                pmax = row.get('_price_max')
                row['price_min'] = normalize(pmin) if pmin is not None else ''
                row['price_max'] = normalize(pmax) if pmax is not None else ''

                lead = row.get('_lead_time')
                row['lead_time'] = normalize(_dec(lead)) if lead is not None else ''

                # Four costs per part. "Whole build" ignores stock and prices
                # the full quantity (matches InvenTree's own BOM price range).
                # "To buy" prices only what we are short of, rounded to packs.
                # A part with only one price uses it for both min and max.
                low, high = _price_pair(pmin, pmax)
                if low is None:
                    totals['missing_price'] += 1
                    for key in PRICE_TOTAL_KEYS:
                        row[key] = ''
                else:
                    costs = {
                        'build_min': low * total,
                        'build_max': high * total,
                        'buy_min': low * order_qty,
                        'buy_max': high * order_qty,
                    }
                    for key, value in costs.items():
                        totals[key] += value
                        row[key] = normalize(value)

            row['reference'] = ', '.join(sorted(r for r in row['_refs'] if r))

        # Buyable-first when we know stock, then by name; otherwise by name.
        if self.export_stock_data:
            rows.sort(
                key=lambda r: (
                    _dec(r.get('shortfall') or 0) <= ZERO,
                    str(r.get('part', '')).lower(),
                )
            )
        else:
            rows.sort(key=lambda r: str(r.get('part', '')).lower())

        # Strip the private working fields before returning.
        for row in rows:
            for key in ('_total', '_available', '_refs', '_level', '_pack',
                        '_price_min', '_price_max',
                        '_supplier', '_sku', '_mpn', '_lead_time',
                        '_supplier_link', '_supplier_price',
                        '_price_updated'):
                row.pop(key, None)

        return rows, totals

    def _process(
        self,
        bom_item: BomItem,
        level: int,
        multiplier: Decimal,
        **kwargs,
    ) -> None:
        """Recursively process one BOM item and its children."""
        part = bom_item.sub_part
        total = _dec(bom_item.quantity) * multiplier
        is_assembly = bool(part.assembly)

        include = not (self.components_only and is_assembly)
        if include:
            self._accumulate(bom_item, part, total, level)

        # Recurse into sub-assemblies unless we have hit the level limit.
        if is_assembly and (self.export_levels <= 0 or level < self.export_levels):
            sub_items = part.get_bom_items()
            sub_items = self.prefetch_queryset(sub_items)
            sub_items = BomItemSerializer.annotate_queryset(sub_items)
            for item in sub_items.all():
                self._process(
                    item,
                    level=level + 1,
                    multiplier=multiplier * _dec(bom_item.quantity),
                    **kwargs,
                )

    def _accumulate(self, bom_item: BomItem, part, total: Decimal, level: int) -> None:
        """Add this occurrence into the collated row for its part."""
        key = part.pk
        existing = self.collated.get(key)

        if existing:
            existing['_total'] += total
            existing['occurrences'] += 1
            existing['_level'] = min(existing['_level'], level)
            if bom_item.reference:
                existing['_refs'].add(bom_item.reference)
            return

        row: dict = {
            'part': part.name,
            'ipn': part.IPN or '',
            'description': part.description or '',
            'occurrences': 1,
            '_total': total,
            '_level': level,
            '_refs': {bom_item.reference} if bom_item.reference else set(),
        }

        # Pull stock and pricing from the BOM serializer once (InvenTree
        # annotates available_stock and pricing onto the queryset).
        if self.export_stock_data or self.export_pricing:
            data = self.serializer_class(bom_item, exporting=True).data

            if self.export_stock_data:
                available = data.get('available_stock')
                row['_available'] = available if available is not None else None

            if self.export_pricing:
                row['_price_min'] = _dec(data.get('pricing_min'), default=None)
                row['_price_max'] = _dec(data.get('pricing_max'), default=None)
                info = self._supplier_info(part)
                row['_supplier'] = info['supplier']
                row['_sku'] = info['sku']
                row['_mpn'] = info['mpn']
                row['_pack'] = info['pack']
                row['_supplier_link'] = info['link']
                row['_supplier_price'] = info['price']
                row['_price_updated'] = info['price_updated']
                # Lead time lives on the part (how long the item takes), so read
                # it from the part regardless of whether a supplier is set.
                row['_lead_time'] = self._lead_time(part, info['supplier_part'])

        self.collated[key] = row

    @staticmethod
    def _supplier_info(part):
        """Cheapest supplier's name, SKU and pack size for a part.

        Returns sensible blanks when no supplier is recorded, so the export
        never fails on an incompletely set up part. 'supplier_part' is the
        chosen SupplierPart (or None) for the lead-time lookup.
        """
        blank = {'supplier': '', 'sku': '', 'mpn': '', 'pack': ONE,
                 'link': '', 'price': None, 'price_updated': '',
                 'supplier_part': None}

        try:
            supplier_parts = list(part.supplier_parts.all())
        except Exception:
            supplier_parts = []

        if not supplier_parts:
            return blank

        best = None
        best_price = None
        for sp in supplier_parts:
            price = CollatedBomExporterPlugin._cheapest_price(sp)
            if price is None:
                continue
            if best_price is None or price < best_price:
                best_price = price
                best = sp

        # Fall back to the first supplier so the buyer still has a lead.
        if best is None:
            best = supplier_parts[0]

        supplier = getattr(best, 'supplier', None)
        return {
            'supplier': getattr(supplier, 'name', '') or '',
            'sku': getattr(best, 'SKU', '') or '',
            'mpn': CollatedBomExporterPlugin._mpn(part, best),
            'pack': CollatedBomExporterPlugin._pack_size(best),
            # The supplier's own product page, so a buyer can go straight to it
            # to check the current price.
            'link': getattr(best, 'link', '') or '',
            # What InvenTree currently holds for this supplier part, which is
            # the number being checked against the supplier's website.
            'price': CollatedBomExporterPlugin._cheapest_price(best),
            'price_updated': CollatedBomExporterPlugin._price_updated(best),
            'supplier_part': best,
        }

    @staticmethod
    def _mpn(part, supplier_part=None):
        """Manufacturer part number for a part.

        The number on a supplier's invoice is often the manufacturer part
        number rather than the supplier SKU, so both are exported for matching.
        Prefers the manufacturer part linked to the chosen supplier part, then
        falls back to any manufacturer part recorded against the part. Returns
        '' when none is recorded.
        """
        if supplier_part is not None:
            mp = getattr(supplier_part, 'manufacturer_part', None)
            mpn = getattr(mp, 'MPN', None)
            if mpn:
                return str(mpn)
        try:
            for mp in part.manufacturer_parts.all():
                mpn = getattr(mp, 'MPN', None)
                if mpn:
                    return str(mpn)
        except Exception:
            pass
        return ''

    def _lead_time(self, part, supplier_part=None):
        """Lead time in days for a part, from wherever it is recorded.

        Lead time is treated as a property of the PART (how long that item
        takes to get), so the part is checked first and works even when the
        part has no supplier. Checks, in order:
          1. a Part parameter named "Lead Time" / "Lead Time (days)",
          2. Part.metadata (key 'lead_time' / 'lead_time_days'),
          3. a "lead_time: 14" tag in the part's notes,
          4. the native SupplierPart.lead_time attribute (days or a duration),
          5. SupplierPart.metadata,
          6. a "lead_time: 14" tag in the supplier part note,
          7. the supplier's default lead time from plugin settings.

        Returns a whole number of days, or None if nothing is recorded.
        """
        # 1. Part parameter (where Charlotte records it).
        value = self._part_parameter_days(part)
        if value is not None:
            return value

        # 2. Part metadata.
        value = self._metadata_days(part)
        if value is not None:
            return value

        # 3. A tag in the part notes.
        note = getattr(part, 'notes', None) or getattr(part, 'note', None) or ''
        value = self._parse_lead_tag(str(note))
        if value is not None:
            return value

        if supplier_part is not None:
            # 4. Native SupplierPart attribute (exists but usually no UI).
            raw = getattr(supplier_part, 'lead_time', None)
            days = getattr(raw, 'days', None)  # timedelta support
            value = (
                _dec(days, default=None) if days is not None
                else _dec(raw, default=None) if raw not in (None, '')
                else None
            )
            if value is not None and value > ZERO:
                return value

            # 5. Supplier part metadata.
            value = self._metadata_days(supplier_part)
            if value is not None:
                return value

            # 6. A tag in the supplier part note.
            note = (getattr(supplier_part, 'note', None)
                    or getattr(supplier_part, 'notes', None) or '')
            value = self._parse_lead_tag(str(note))
            if value is not None:
                return value

        # 7. Supplier default lead time from plugin settings (fallback so
        #    every part gets an approximate number).
        return self._supplier_default_days(part, supplier_part)

    def _supplier_default_days(self, part, supplier_part=None):
        """Fallback lead time from the 'Supplier default lead times' setting.

        Matches the part's supplier name against the user's list of
        "Supplier = days" lines. Returns days, or None if no match.
        """
        defaults = self._parse_supplier_defaults()
        if not defaults:
            return None

        # Collect candidate supplier names for this part.
        names = []
        if supplier_part is not None:
            sup = getattr(supplier_part, 'supplier', None)
            if getattr(sup, 'name', None):
                names.append(sup.name)
        try:
            for sp in part.supplier_parts.all():
                sup = getattr(sp, 'supplier', None)
                if getattr(sup, 'name', None):
                    names.append(sup.name)
        except Exception:
            pass

        for name in names:
            key = name.strip().lower()
            if key in defaults:
                return defaults[key]
        return None

    def _parse_supplier_defaults(self):
        """Parse the 'Supplier = days' settings block into {name_lower: days}."""
        raw = self.get_setting('SUPPLIER_LEAD_DEFAULTS') or ''
        out = {}
        for line in str(raw).splitlines():
            if '=' not in line:
                continue
            name, _sep, days = line.partition('=')
            name = name.strip().lower()
            value = _dec(days.strip(), default=None)
            if name and value is not None and value > ZERO:
                out[name] = value
        return out

    @staticmethod
    def _metadata_days(obj):
        """Read a lead-time value from a model's metadata dict, if present."""
        try:
            meta = obj.metadata or {}
        except Exception:
            return None
        for key in ('lead_time', 'lead_time_days', 'leadTime'):
            if key in meta:
                value = _dec(meta[key], default=None)
                if value is not None and value > ZERO:
                    return value
        return None

    @staticmethod
    def _parse_lead_tag(text):
        """Pull a lead-time number out of free text like 'lead_time: 14'."""
        import re

        match = re.search(
            r'lead[\s_]*(?:time)?\s*[:=]?\s*(\d+(?:\.\d+)?)',
            text,
            flags=re.IGNORECASE,
        )
        if match:
            value = _dec(match.group(1), default=None)
            if value is not None and value > ZERO:
                return value
        return None

    @staticmethod
    def _part_parameter_days(part):
        """Read a 'Lead Time' part parameter, if one is set.

        Matches any parameter whose name contains both 'lead' and 'time', and
        copes with values stored as a plain number, a numeric field, or text
        like '21 days'.
        """
        try:
            params = part.get_parameters()
        except Exception:
            try:
                params = part.parameters.all()
            except Exception:
                params = []

        for param in params:
            template = getattr(param, 'template', None)
            name = str(getattr(template, 'name', '') or '').lower()
            if 'lead' in name and 'time' in name:
                # Prefer InvenTree's parsed numeric value when available.
                value = _dec(getattr(param, 'data_numeric', None), default=None)
                if value is None:
                    value = CollatedBomExporterPlugin._first_number(
                        getattr(param, 'data', None)
                    )
                if value is not None and value > ZERO:
                    return value
        return None

    @staticmethod
    def _first_number(value):
        """Pull the first number out of a value like '21' or '21 days'."""
        if value is None:
            return None
        import re

        match = re.search(r'\d+(?:\.\d+)?', str(value))
        return _dec(match.group(0), default=None) if match else None

    @staticmethod
    def _cheapest_break(supplier_part):
        """Cheapest price break for a supplier part, as (per_unit, break).

        Returns (None, None) when the part has no usable price break. Price and
        'last updated' are both read from this one result so the date on the
        export always belongs to the price next to it.
        """
        breaks = []
        for attr in ('pricebreaks', 'price_breaks'):
            manager = getattr(supplier_part, attr, None)
            if manager is not None:
                try:
                    breaks = list(manager.all())
                    break
                except Exception:
                    breaks = []

        pack = CollatedBomExporterPlugin._pack_size(supplier_part)
        pack = pack if pack > ZERO else ONE

        cheapest = None
        chosen = None
        for pb in breaks:
            raw = getattr(pb, 'price', None)
            if raw is None:
                continue
            price = _dec(raw, default=None)
            if price is None:
                continue
            per_unit = price / pack
            if cheapest is None or per_unit < cheapest:
                cheapest = per_unit
                chosen = pb
        return cheapest, chosen

    @staticmethod
    def _cheapest_price(supplier_part):
        """Lowest per-unit price across a supplier part's price breaks."""
        price, _pb = CollatedBomExporterPlugin._cheapest_break(supplier_part)
        return price

    @staticmethod
    def _price_updated(supplier_part):
        """Date the cheapest price break was last updated, as YYYY-MM-DD.

        InvenTree stamps `updated` on every price break (MetaMixin). Blank when
        there is no price break, or on an older InvenTree without the field.
        """
        _price, pb = CollatedBomExporterPlugin._cheapest_break(supplier_part)
        if pb is None:
            return ''
        stamp = getattr(pb, 'updated', None)
        if stamp is None:
            return ''
        try:
            return stamp.date().isoformat()
        except AttributeError:
            return str(stamp)[:10]

    @staticmethod
    def _pack_size(supplier_part):
        """Pack / minimum order multiple for a supplier part (defaults to 1)."""
        for attr in ('pack_quantity_native', 'multiple'):
            raw = getattr(supplier_part, attr, None)
            if raw is None:
                continue
            value = _dec(raw, default=None)
            if value is not None and value > ZERO:
                return value
        return ONE

    def update_headers(self, headers, context, **kwargs):
        """Replace the default columns with the collated column set.

        IPN, Supplier SKU and Manufacturer Part No are all included so the
        rows can be matched against supplier invoices (which quote whichever
        number they like). Description is placed on the far right so the
        quantities and pricing read first.
        """
        columns: "OrderedDict[str, str]" = OrderedDict()
        columns['part'] = _('Part')
        columns['ipn'] = _('IPN')
        columns['bom_level'] = _('BOM Level')
        columns['total_quantity'] = _('Total Quantity Required')

        if self.export_stock_data:
            columns['available_stock'] = _('Current Stock')
            columns['shortfall'] = _('Shortfall')
            columns['buildable'] = _('Enough In Stock')

        if self.export_pricing:
            columns['supplier'] = _('Supplier')
            columns['supplier_sku'] = _('Supplier SKU')
            columns['mpn'] = _('Manufacturer Part No')
            columns['supplier_link'] = _('Supplier Link')
            columns['supplier_price'] = _('Supplier Price (InvenTree)')
            columns['price_updated'] = _('Price Updated')
            columns['pack_size'] = _('Pack Size')
            columns['order_quantity'] = _('Order Qty')
            columns['price_min'] = _('Price Min')
            columns['price_max'] = _('Price Max')
            for key, label in PRICE_TOTAL_COLUMNS:
                columns[key] = label
            columns['lead_time'] = _('Lead Time (days)')

        columns['occurrences'] = _('Recurrences')
        columns['description'] = _('Description')
        return columns

    # ---- One-click styled download -----------------------------------------
    # This is the "always looks like that" path. The export dialog can only
    # write plain data, so a fully styled workbook (colours, tick column,
    # est. delivery) is built here with openpyxl and served as a download.

    DOWNLOAD_COLUMNS = [
        ('ordered', _('Ordered')),
        ('part', _('Part')),
        ('ipn', _('IPN')),
        ('bom_level', _('BOM Level')),
        ('total_quantity', _('Total Quantity Required')),
        ('available_stock', _('Current Stock')),
        ('shortfall', _('Shortfall')),
        ('buildable', _('Enough In Stock')),
        ('supplier', _('Supplier')),
        ('supplier_sku', _('Supplier SKU')),
        ('mpn', _('Manufacturer Part No')),
        ('supplier_link', _('Supplier Link')),
        ('supplier_price', _('Supplier Price (InvenTree)')),
        ('price_updated', _('Price Updated')),
        ('order_quantity', _('Order Qty')),
        ('price_min', _('Price Min')),
        ('price_max', _('Price Max')),
        *PRICE_TOTAL_COLUMNS,
        ('lead_time', _('Lead Time (days)')),
        ('est_delivery', _('Est. Delivery (if ordered today)')),
        ('occurrences', _('Recurrences')),
        ('description', _('Description')),
    ]

    LEAD_HELP = (
        "Lead time is how long the item takes to get, in days. Record it on the "
        "Part (Part > Parameters: 'Lead Time (days)', or Part > Notes: "
        "'lead_time: 14'). Amber cells have none set yet."
    )

    def setup_urls(self):
        """Expose the styled download at /plugin/collated-bom-exporter/."""
        from django.urls import path

        return [
            path('download/<int:pk>/', self.download_formatted_bom,
                 name='collated-bom-download'),
            path('download-category/<int:pk>/', self.download_category_bom,
                 name='collated-bom-download-category'),
            path('download-build/<int:pk>/', self.download_build_bom,
                 name='collated-bom-download-build'),
            path('panel.js', self.serve_panel_js, name='collated-bom-panel-js'),
            path('digikey-test/', self.digikey_test,
                 name='collated-bom-digikey-test'),
            path('digikey-apply/', self.digikey_apply,
                 name='collated-bom-digikey-apply'),
        ]

    # ---- Part-page button (custom UI panel) --------------------------------

    def get_ui_panels(self, request, context, **kwargs):
        """Add a 'Collated BOM' download panel to Part, Category and Build pages.

        On a Part page it downloads that assembly's collated BOM (assemblies
        only). On a Category page it downloads one combined collated BOM for
        every assembly in the category and its sub-categories. On a Build Order
        (Manufacturing) page it downloads the BOM for the part being built,
        scaled to the build quantity.
        """
        target = context.get('target_model') or context.get('model')
        pk = context.get('target_id') or context.get('pk') or context.get('id')
        if pk is None:
            return []

        if target == 'part':
            # Only show for assemblies.
            try:
                part = Part.objects.get(pk=pk)
                if not getattr(part, 'assembly', False):
                    return []
            except Exception:
                pass
            return [self._bom_panel(
                f'/plugin/{self.SLUG}/download/{pk}/', pk, _('Collated BOM'))]

        if target == 'build':
            # Manufacturing: export everything needed for this build order.
            return [self._bom_panel(
                f'/plugin/{self.SLUG}/download-build/{pk}/', pk,
                _('Collated BOM'))]

        if target == 'partcategory':
            # Only show when the category (or its children) has an assembly.
            try:
                from part.models import PartCategory
                category = PartCategory.objects.get(pk=pk)
                if not self._category_assemblies(category):
                    return []
            except Exception:
                pass
            return [self._bom_panel(
                f'/plugin/{self.SLUG}/download-category/{pk}/', pk,
                _('Collated BOM (Category)'))]

        return []

    def _bom_panel(self, download_url, pk, title):
        """Build one 'Collated BOM' UI panel descriptor."""
        return {
            'key': 'collated-bom',
            'title': title,
            'label': title,
            'icon': 'ti:file-spreadsheet:outline',
            # Served by this plugin's own URL (see serve_panel_js), not a
            # static file.
            'source': f'/plugin/{self.SLUG}/panel.js',
            'context': {
                'download_url': download_url,
                'pk': pk,
            },
        }

    def serve_panel_js(self, request):
        """Serve the small JS module that renders the download button."""
        from django.http import HttpResponse

        js = """
// InvenTree may call renderPanel(target, context) or renderPanel({target,
// context, ...}). Handle both, and dig the download URL / part id out of
// whatever shape the context arrives in.
export function renderPanel(a, b) {
    let target = a;
    let ctx = b;
    if (a && typeof a === 'object' && (a.target || a.ref || a.model)) {
        target = a.target || a.ref;
        ctx = a.context || a;
    }
    const el = (target && target.ref) ? target.ref : target;

    let url = '';
    let pk = '';
    if (ctx) {
        const inner = ctx.context || ctx;
        url = inner.download_url || '';
        pk = inner.pk || inner.id || inner.target_id ||
             (inner.instance && inner.instance.pk) || '';
    }
    if (!url) {
        url = '/plugin/collated-bom-exporter/download/' + pk + '/';
    }
    renderLink(el, url);
}

function renderLink(el, url) {
    if (!el) { return; }
    el.innerHTML =
        '<div style="padding:1rem;">' +
        '<a href="' + url + '" download ' +
        'style="display:inline-block;padding:10px 18px;background:#1F2A37;' +
        'color:#fff;border-radius:6px;text-decoration:none;font-weight:600;">' +
        'Download collated BOM (Excel)</a>' +
        '<p style="margin-top:10px;color:#6b7280;font-size:0.9em;">' +
        'Flat, collated parts with colours, order quantities, lead time and ' +
        'totals. Nothing else to do - just open the file.</p>' +
        '</div>';
}

export default renderPanel;
"""
        response = HttpResponse(js, content_type='application/javascript')
        # Allow the frontend to import it as a module without cache surprises.
        response['Cache-Control'] = 'no-cache'
        return response

    # ---- DigiKey lead-time lookup (read-only test) -------------------------

    DIGIKEY_TOKEN_URL = 'https://api.digikey.com/v1/oauth2/token'
    DIGIKEY_DETAILS_URL = 'https://api.digikey.com/products/v4/search/{pn}/productdetails'

    def _digikey_token(self):
        """Fetch a 2-legged OAuth access token. Returns (token, error)."""
        import requests

        client_id = (self.get_setting('DIGIKEY_CLIENT_ID') or '').strip()
        client_secret = (self.get_setting('DIGIKEY_CLIENT_SECRET') or '').strip()
        if not client_id or not client_secret:
            return None, 'DigiKey Client ID / Secret not set in plugin settings.'

        try:
            resp = requests.post(
                self.DIGIKEY_TOKEN_URL,
                data={
                    'client_id': client_id,
                    'client_secret': client_secret,
                    'grant_type': 'client_credentials',
                },
                timeout=20,
            )
        except Exception as exc:
            return None, f'Token request failed: {exc}'

        if resp.status_code != 200:
            return None, f'Token error {resp.status_code}: {resp.text[:200]}'
        return resp.json().get('access_token'), None

    def _digikey_lookup(self, token, product_number):
        """Look up one DigiKey part. Returns dict with lead_days / qty / error."""
        import re

        import requests

        client_id = (self.get_setting('DIGIKEY_CLIENT_ID') or '').strip()
        locale = (self.get_setting('DIGIKEY_LOCALE_SITE') or 'AU').strip()
        headers = {
            'Authorization': f'Bearer {token}',
            'X-DIGIKEY-Client-Id': client_id,
            'X-DIGIKEY-Locale-Site': locale,
            'X-DIGIKEY-Locale-Language': 'en',
            'X-DIGIKEY-Locale-Currency': 'AUD',
            'Accept': 'application/json',
        }
        url = self.DIGIKEY_DETAILS_URL.format(pn=product_number)
        try:
            resp = requests.get(url, headers=headers, timeout=20)
        except Exception as exc:
            return {'error': f'{exc}'}

        if resp.status_code == 404:
            return {'error': 'discontinued / not found'}
        if resp.status_code != 200:
            return {'error': f'error {resp.status_code}'}

        try:
            product = resp.json().get('Product', {}) or {}
        except Exception:
            return {'error': 'Bad JSON response'}

        lead_raw = product.get('ManufacturerLeadWeeks')
        weeks = None
        if lead_raw is not None:
            match = re.search(r'\d+(?:\.\d+)?', str(lead_raw))
            if match:
                weeks = float(match.group(0))
        factory_days = int(round(weeks * 7)) if weeks is not None else None

        qty = product.get('QuantityAvailable')
        try:
            qty_num = float(qty)
        except (TypeError, ValueError):
            qty_num = 0

        # In stock -> real shipping time; out of stock -> factory lead weeks.
        if qty_num and qty_num > 0:
            try:
                effective_days = int(self.get_setting('DIGIKEY_INSTOCK_LEAD_DAYS') or 7)
            except (TypeError, ValueError):
                effective_days = 7
        else:
            effective_days = factory_days

        return {
            'lead_weeks': lead_raw,
            'factory_days': factory_days,
            'effective_days': effective_days,
            'qty': qty,
            'in_stock': qty_num > 0,
            'error': None,
        }

    def digikey_test(self, request):
        """Read-only: show what DigiKey returns for your DigiKey parts.

        Writes nothing. Lets you check accuracy before enabling write-back.
        """
        from company.models import SupplierPart

        token, error = self._digikey_token()
        if error:
            return HttpResponse(
                f'<h3>DigiKey test</h3><p style="color:#b00">{error}</p>',
                content_type='text/html',
            )

        parts = list(
            SupplierPart.objects.filter(
                supplier__name__icontains='digikey'
            ).select_related('part', 'supplier')[:15]
        )

        rows = []
        for sp in parts:
            sku = getattr(sp, 'SKU', '') or ''
            part_name = getattr(getattr(sp, 'part', None), 'name', '') or ''
            info = self._digikey_lookup(token, sku) if sku else {'error': 'no SKU'}
            if info.get('error'):
                cells = f'<td colspan="4" style="color:#b00">{info["error"]}</td>'
            else:
                stock = 'In stock' if info.get('in_stock') else 'Out of stock'
                cells = (
                    f'<td><b>{info.get("effective_days")}</b></td>'
                    f'<td>{stock} ({info.get("qty")})</td>'
                    f'<td>{info.get("factory_days")}</td>'
                    f'<td>{info.get("lead_weeks")}</td>'
                )
            rows.append(
                f'<tr><td>{part_name}</td><td>{sku}</td>{cells}</tr>'
            )

        last_run = self.get_setting('DIGIKEY_LAST_RUN') or 'never'
        html = (
            '<h3>DigiKey lead-time test (read-only, nothing saved)</h3>'
            f'<p><b>This page shows a sample of {len(parts)} parts only</b>, just '
            'to check accuracy quickly. The daily background job and the apply '
            'step process <b>every</b> DigiKey part - there is no 15 limit on '
            'those.</p>'
            f'<p><b>Lead days</b> is what gets written: in stock -> shipping '
            'estimate, out of stock -> factory lead weeks.</p>'
            f'<p style="color:#555;">DigiKey lead times last auto-refreshed: '
            f'<b>{last_run}</b>. They refresh automatically every day.</p>'
            '<table border="1" cellpadding="6" cellspacing="0" '
            'style="border-collapse:collapse;font-family:sans-serif;">'
            '<tr style="background:#1F2A37;color:#fff;">'
            '<th>Part</th><th>DigiKey SKU</th><th>Lead days</th>'
            '<th>Stock</th><th>Factory days</th><th>Factory (weeks)</th></tr>'
            + ''.join(rows) + '</table>'
            '<p style="margin-top:14px;font-family:sans-serif;">The daily job '
            'keeps these current automatically. To fill them in right now for '
            '<b>all</b> parts, visit <b>digikey-apply/</b>.</p>'
        )
        return HttpResponse(html, content_type='text/html')

    def _set_part_lead_time(self, part, days, overwrite=False):
        """Write a lead time onto a part. Returns a short action string.

        Uses a 'Lead Time (days)' part parameter (created once if missing).
        With overwrite=False, never touches an existing value (manual entries
        win). With overwrite=True (the daily refresh), it keeps the value
        current with the latest DigiKey number.
        """
        from part.models import PartParameter, PartParameterTemplate

        if days is None:
            return 'skipped (no lead time)'

        template, _created = PartParameterTemplate.objects.get_or_create(
            name='Lead Time (days)',
            defaults={'units': 'day'},
        )
        existing = PartParameter.objects.filter(part=part, template=template).first()
        has_value = existing and str(existing.data).strip() not in ('', 'None')
        if has_value and not overwrite:
            return 'skipped (already set)'
        if has_value and str(existing.data).strip() == str(int(days)):
            return 'unchanged'

        PartParameter.objects.update_or_create(
            part=part, template=template,
            defaults={'data': str(int(days))},
        )
        return ('updated' if has_value else 'set') + f' {int(days)}'

    def update_digikey_lead_times(self):
        """Daily background refresh of DigiKey lead times (runs in the worker).

        Processes ALL DigiKey supplier parts, overwriting so the numbers stay
        current as stock/lead times change. Records when it last ran.
        """
        import logging

        from company.models import SupplierPart

        logger = logging.getLogger('inventree')

        token, error = self._digikey_token()
        if error:
            logger.warning('DigiKey lead-time refresh skipped: %s', error)
            return

        parts = SupplierPart.objects.filter(
            supplier__name__icontains='digikey'
        ).select_related('part')

        updated = 0
        checked = 0
        for sp in parts:
            sku = getattr(sp, 'SKU', '') or ''
            part = getattr(sp, 'part', None)
            if not sku or part is None:
                continue
            checked += 1
            info = self._digikey_lookup(token, sku)
            if info.get('error'):
                continue
            action = self._set_part_lead_time(
                part, info.get('effective_days'), overwrite=True)
            if action.startswith(('set', 'updated')):
                updated += 1

        stamp = timezone.now().strftime('%Y-%m-%d %H:%M')
        try:
            self.set_setting('DIGIKEY_LAST_RUN', stamp)
        except Exception:
            pass
        logger.info(
            'DigiKey lead-time refresh: checked %s, updated %s at %s',
            checked, updated, stamp)

    def digikey_apply(self, request):
        """Fetch DigiKey lead times and write them into parts (only if empty)."""
        from company.models import SupplierPart

        token, error = self._digikey_token()
        if error:
            return HttpResponse(
                f'<h3>DigiKey apply</h3><p style="color:#b00">{error}</p>',
                content_type='text/html',
            )

        parts = list(
            SupplierPart.objects.filter(
                supplier__name__icontains='digikey'
            ).select_related('part', 'supplier')
        )

        rows = []
        set_count = 0
        for sp in parts:
            sku = getattr(sp, 'SKU', '') or ''
            part = getattr(sp, 'part', None)
            name = getattr(part, 'name', '') or ''
            if not sku or part is None:
                rows.append(f'<tr><td>{name}</td><td>{sku}</td><td>no SKU/part</td></tr>')
                continue
            info = self._digikey_lookup(token, sku)
            if info.get('error'):
                rows.append(
                    f'<tr><td>{name}</td><td>{sku}</td>'
                    f'<td style="color:#b00">{info["error"][:80]}</td></tr>')
                continue
            action = self._set_part_lead_time(part, info.get('effective_days'))
            if action.startswith('set'):
                set_count += 1
            rows.append(
                f'<tr><td>{name}</td><td>{sku}</td>'
                f'<td>{info.get("effective_days")} days - {action}</td></tr>')

        html = (
            '<h3>DigiKey apply - lead times written to parts</h3>'
            f'<p>Checked {len(parts)} DigiKey parts, set lead time on '
            f'<b>{set_count}</b> (only ones that had none).</p>'
            '<table border="1" cellpadding="6" cellspacing="0" '
            'style="border-collapse:collapse;font-family:sans-serif;">'
            '<tr style="background:#1F2A37;color:#fff;">'
            '<th>Part</th><th>DigiKey SKU</th><th>Result</th></tr>'
            + ''.join(rows) + '</table>'
        )
        return HttpResponse(html, content_type='text/html')

    @staticmethod
    def _category_assemblies(category):
        """Every assembly part in a category and its sub-categories.

        Walks down into nested sub-categories (MPTT descendants) so one export
        covers the whole branch. Returns active assemblies, sorted by name.
        """
        try:
            categories = category.get_descendants(include_self=True)
        except Exception:
            categories = [category]

        return list(
            Part.objects.filter(category__in=categories, assembly=True, active=True)
            .order_by('name')
        )

    def download_category_bom(self, request, pk):
        """Build one combined collated BOM for every assembly in a category.

        Assumes you are building one of each assembly in the category (and its
        sub-categories); parts shared across those assemblies are rolled into a
        single line with the true total.
        """
        from part.models import PartCategory

        try:
            category = PartCategory.objects.get(pk=pk)
        except PartCategory.DoesNotExist:
            return HttpResponse('Category not found', status=404)

        # Same full-detail options as the one-click part download.
        self.serializer_class = BomItemSerializer
        self.components_only = True
        self.export_levels = 0
        self.export_stock_data = True
        self.export_pricing = True
        self.round_to_packs = True

        assemblies = self._category_assemblies(category)
        if not assemblies:
            return HttpResponse(
                'No assemblies found in this category (or its sub-categories).',
                status=404,
            )

        # Treat every assembly's top-level BOM items as one combined set so
        # _collate_rows rolls shared parts together across all of them.
        combined = []
        for part in assemblies:
            items = BomItemSerializer.annotate_queryset(
                self.prefetch_queryset(part.get_bom_items())
            )
            combined.extend(list(items))

        rows, totals = self._collate_rows(combined)

        content = self._build_workbook_bytes(rows, totals)
        date = timezone.now().date().isoformat()
        safe_name = ''.join(
            c if c.isalnum() or c in '-_' else '_' for c in str(category.name))
        filename = f'Collated_BOM_Category_{safe_name}_{date}.xlsx'
        response = HttpResponse(
            content,
            content_type=(
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            ),
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    def download_build_bom(self, request, pk):
        """Collated BOM for a Build Order, scaled to the build quantity."""
        try:
            from build.models import Build
            build = Build.objects.get(pk=pk)
        except Exception:
            return HttpResponse('Build order not found', status=404)

        part = getattr(build, 'part', None)
        if part is None:
            return HttpResponse('Build order has no part', status=404)

        quantity = _dec(getattr(build, 'quantity', ONE), ONE) or ONE

        self.serializer_class = BomItemSerializer
        self.components_only = True
        self.export_levels = 0
        self.export_stock_data = True
        self.export_pricing = True
        self.round_to_packs = True

        items = BomItemSerializer.annotate_queryset(
            self.prefetch_queryset(part.get_bom_items())
        )
        rows, totals = self._collate_rows(items, multiplier=quantity)

        content = self._build_workbook_bytes(rows, totals)
        date = timezone.now().date().isoformat()
        reference = getattr(build, 'reference', '') or f'build-{pk}'
        safe_name = ''.join(
            c if c.isalnum() or c in '-_' else '_' for c in str(reference)
        )
        filename = f'Collated_BOM_{safe_name}_{date}.xlsx'
        response = HttpResponse(
            content,
            content_type=(
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            ),
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    def download_formatted_bom(self, request, pk):
        """Build and return the fully styled collated BOM for a part."""
        try:
            part = Part.objects.get(pk=pk)
        except Part.DoesNotExist:
            return HttpResponse('Part not found', status=404)

        # One-click download includes everything.
        self.serializer_class = BomItemSerializer
        self.components_only = True
        self.export_levels = 0
        self.export_stock_data = True
        self.export_pricing = True
        self.round_to_packs = True

        items = BomItemSerializer.annotate_queryset(
            self.prefetch_queryset(part.get_bom_items())
        )
        rows, totals = self._collate_rows(items)

        content = self._build_workbook_bytes(rows, totals)
        date = timezone.now().date().isoformat()
        safe_name = ''.join(c if c.isalnum() or c in '-_' else '_' for c in str(part.name))
        filename = f'Collated_BOM_{safe_name}_{date}.xlsx'
        response = HttpResponse(
            content,
            content_type=(
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            ),
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    @staticmethod
    def _add_price_summary(ws, idx, total_row, missing_price):
        """Price summary block under the table: lowest and highest cost for
        the whole build (ignores stock) and for what we still need to buy
        (uses current stock). Each figure points at the TOTAL row cell, so the
        two can never disagree.
        """
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        label_col = idx['part'] + 1
        low_col, high_col = label_col + 3, label_col + 4
        start = total_row + 2
        header_fill = PatternFill('solid', fgColor='1F2A37')
        header_font = Font(bold=True, color='FFFFFF')

        def ref(key):
            return f'={get_column_letter(idx[key] + 1)}{total_row}'

        lines = [
            ('Price summary', 'Lowest', 'Highest'),
            ('Whole build (ignores stock)', ref('build_min'), ref('build_max')),
            ('To buy (uses current stock)', ref('buy_min'), ref('buy_max')),
        ]
        for offset, (label, low, high) in enumerate(lines):
            r = start + offset
            ws.merge_cells(start_row=r, start_column=label_col,
                           end_row=r, end_column=low_col - 1)
            cells = (ws.cell(row=r, column=label_col, value=label),
                     ws.cell(row=r, column=low_col, value=low),
                     ws.cell(row=r, column=high_col, value=high))
            for cell in cells:
                if offset == 0:
                    cell.fill, cell.font = header_fill, header_font
                else:
                    cell.font = Font(bold=cell.column == label_col)
            for cell in cells[1:]:
                cell.number_format = '$#,##0.00'
                cell.alignment = Alignment(horizontal='right')

        note = ('Whole build prices the full quantity of every part. To buy '
                'prices only the shortfall, rounded up to pack size.')
        if missing_price:
            note += (f' {missing_price} part(s) have no price in InvenTree and '
                     'are left out of all four totals.')
        cell = ws.cell(row=start + len(lines), column=label_col, value=note)
        cell.font = Font(italic=True, color='6B7280')

    def _build_workbook_bytes(self, rows, totals):
        """Render the collated rows into a styled .xlsx and return the bytes."""
        import io

        from openpyxl import Workbook
        from openpyxl.comments import Comment
        from openpyxl.formatting.rule import CellIsRule, FormulaRule
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
        from openpyxl.worksheet.datavalidation import DataValidation

        keys = [k for k, _label in self.DOWNLOAD_COLUMNS]
        labels = [str(label) for _k, label in self.DOWNLOAD_COLUMNS]
        idx = {k: i for i, k in enumerate(keys)}
        tick = '✔'

        def num(v):
            if v is None or v == '':
                return None
            if isinstance(v, Decimal):
                return float(v)
            if isinstance(v, (int, float)):
                return v
            try:
                return float(str(v))
            except (ValueError, TypeError):
                return None

        wb = Workbook()
        ws = wb.active
        ws.title = 'Collated BOM'
        ws.append(labels)

        for row in rows:
            out = []
            for k in keys:
                if k in ('ordered', 'est_delivery'):
                    out.append('')
                    continue
                v = row.get(k, '')
                if isinstance(v, Decimal):
                    v = float(v)
                elif k == 'buildable' and v != '':
                    v = str(v)
                out.append(v)
            ws.append(out)

        # TOTAL row: money summed, lead time as the longest (critical path).
        total = [''] * len(keys)
        total[idx['part']] = 'TOTAL'
        for key in PRICE_TOTAL_KEYS:
            total[idx[key]] = float(totals[key])
        leads = [num(r.get('lead_time')) for r in rows]
        leads = [x for x in leads if x is not None]
        if leads:
            total[idx['lead_time']] = max(leads)
        ws.append(total)

        n = len(keys)
        first, last = 2, 1 + len(rows)
        total_row = ws.max_row

        header_fill = PatternFill('solid', fgColor='1F2A37')
        header_font = Font(bold=True, color='FFFFFF')
        green_fill = PatternFill('solid', fgColor='C6EFCE')
        green_font = Font(color='006100')
        red_fill = PatternFill('solid', fgColor='FFC7CE')
        red_font = Font(color='9C0006')
        amber_fill = PatternFill('solid', fgColor='FFF2CC')
        amber_font = Font(color='9C6500', italic=True)
        ordered_fill = PatternFill('solid', fgColor='E8EAED')
        ordered_font = Font(strike=True, color='6B7280')
        top_border = Border(top=Side(style='thin', color='9AA0A6'))

        for c in range(1, n + 1):
            hc = ws.cell(row=1, column=c)
            hc.fill = header_fill
            hc.font = header_font
            hc.alignment = Alignment(vertical='center', wrap_text=True)
        ws.freeze_panes = 'B2'
        ws.auto_filter.ref = f'A1:{get_column_letter(n)}1'

        for key in MONEY_KEYS:
            c = idx[key] + 1
            for r in range(2, total_row + 1):
                ws.cell(row=r, column=c).number_format = '$#,##0.00'

        # Supplier links open the product page straight from the sheet.
        link_col = idx['supplier_link'] + 1
        link_font = Font(color='0563C1', underline='single')
        for r in range(2, total_row + 1):
            cell = ws.cell(row=r, column=link_col)
            url = str(cell.value or '').strip()
            if url.startswith('http'):
                cell.hyperlink = url
                cell.font = link_font

        if rows:
            # Enough In Stock: solid fills (always visible), plus a live rule
            # so edits recolour too. Green = Yes, red = No.
            bcol = idx['buildable'] + 1
            for r in range(first, last + 1):
                cellv = ws.cell(row=r, column=bcol)
                token = str(cellv.value).strip().lower() if cellv.value not in (None, '') else ''
                if token == 'yes':
                    cellv.fill, cellv.font = green_fill, green_font
                elif token == 'no':
                    cellv.fill, cellv.font = red_fill, red_font
            col = get_column_letter(bcol)
            rng = f'{col}{first}:{col}{last}'
            ws.conditional_formatting.add(rng, CellIsRule(
                operator='equal', formula=['"Yes"'], fill=green_fill, font=green_font))
            ws.conditional_formatting.add(rng, CellIsRule(
                operator='equal', formula=['"No"'], fill=red_fill, font=red_font))

            # Ordered checkbox: empty box by default, pick the ticked box to
            # mark it ordered. Row greys out when ticked.
            unticked, ticked = '☐', '☑'
            oc_idx = idx['ordered'] + 1
            oc = get_column_letter(oc_idx)
            dv = DataValidation(
                type='list', formula1=f'"{unticked},{ticked}"', allow_blank=True)
            dv.promptTitle = 'Ordered?'
            dv.prompt = 'Tick the box to mark this line as ordered'
            ws.add_data_validation(dv)
            dv.add(f'{oc}{first}:{oc}{last}')
            for r in range(first, last + 1):
                cellv = ws.cell(row=r, column=oc_idx)
                cellv.value = unticked
                cellv.alignment = Alignment(horizontal='center')
            ws.conditional_formatting.add(
                f'A{first}:{get_column_letter(n)}{last}',
                FormulaRule(formula=[f'${oc}{first}="{ticked}"'],
                            fill=ordered_fill, font=ordered_font),
            )

            # Est. Delivery = today + lead time; amber where no lead time set.
            lc = get_column_letter(idx['lead_time'] + 1)
            dc_i = idx['est_delivery'] + 1
            ws.cell(row=1, column=idx['lead_time'] + 1).comment = Comment(
                self.LEAD_HELP, 'BOM Collator')
            for r in range(first, last + 1):
                lead_cell = ws.cell(row=r, column=idx['lead_time'] + 1)
                dc = ws.cell(row=r, column=dc_i)
                dc.value = (
                    f'=IF(${lc}{r}="","Add lead time to the Part",TODAY()+${lc}{r})'
                )
                dc.number_format = 'dd/mm/yyyy'
                dc.alignment = Alignment(horizontal='center')
                if num(lead_cell.value) is None:
                    lead_cell.fill = amber_fill
                    dc.fill = amber_fill
                    dc.font = amber_font

            total_lead = ws.cell(row=total_row, column=idx['lead_time'] + 1)
            if num(total_lead.value) is not None:
                td = ws.cell(row=total_row, column=dc_i)
                td.value = f'=TODAY()+${lc}{total_row}'
                td.number_format = 'dd/mm/yyyy'
                td.alignment = Alignment(horizontal='center')

        for c in range(1, n + 1):
            tc = ws.cell(row=total_row, column=c)
            tc.font = Font(bold=True)
            tc.border = top_border
            if keys[c - 1] in MONEY_KEYS:
                tc.number_format = '$#,##0.00'

        self._add_price_summary(ws, idx, total_row, totals['missing_price'])

        for c, key in enumerate(keys, start=1):
            if key == 'ordered':
                ws.column_dimensions[get_column_letter(c)].width = 9
                continue
            longest = len(labels[c - 1])
            for r in range(2, total_row + 1):
                v = ws.cell(row=r, column=c).value
                if v is not None and not str(v).startswith('='):
                    longest = max(longest, len(str(v)))
            cap = 45 if key in ('description', 'supplier_link') else 30
            ws.column_dimensions[get_column_letter(c)].width = min(
                max(longest + 2, 10), cap)

        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()
