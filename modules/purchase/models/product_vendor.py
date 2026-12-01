# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import money_is_zero
from datetime import date, datetime


def _as_date(value):
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    if isinstance(value, datetime):
        return value.date()
    return value


def _ranked_first(entries, variant_id):
    """The entry that prices: one for this exact variant first, then a product-level one,
    then any — over entries already in `sequence, min_qty DESC, price` order."""
    if not entries:
        return None
    if variant_id:
        for entry in entries:
            if entry.product_variant_id == variant_id:
                return entry
    for entry in entries:
        if not entry.product_variant_id:
            return entry
    return entries[0]


def _net_price_in(line, price_uom):
    """An order line's unit price after its discount, restated per `price_uom`.

    The inverse of how a line is priced from an entry (`price_terms`): there an entry's
    per-vendor-unit price is scaled by line factor / entry factor, so here by the reverse.
    """
    net = line.unit_price * (1.0 - line.discount / 100.0)
    if price_uom and line.uom and line.uom.id != price_uom.id:
        net = net * ((price_uom.factor or 1.0) / (line.uom.factor or 1.0))
    return net


class ProductVendor(Model):
    """Vendor-specific pricing and lead time for a product."""

    _verbose_name = "Product Vendor"
    _name_field = "vendor"
    _order_by = ["sequence ASC", "min_qty ASC", "price ASC"]

    # === Vendor ===
    vendor = ManyToOne(
        "Contact",
        required=True,
        on_delete="CASCADE",
        related_name="product_vendor_entries",
        description="Vendor",
    )

    # === Product ===
    product = ManyToOne(
        "Product",
        required=True,
        on_delete="CASCADE",
        related_name="vendor_pricelists",
        description="Product",
        searchable=["default_code"],
    )
    product_variant = ManyToOne(
        "ProductVariant",
        on_delete="CASCADE",
        related_name="vendor_pricelists",
        description="Product Variant",
        hint="Leave empty to apply to all variants",
    )

    # === Vendor Product Info ===
    vendor_product_name = Char(
        max_length=255,
        description="Vendor Product Name",
        searchable=True,
        hint="Product name used by the vendor",
    )
    vendor_product_code = Char(
        max_length=100,
        description="Vendor Code",
        searchable=True,
        hint="Product code/SKU used by the vendor",
    )
    vendor_uom = ManyToOne(
        "UoM",
        on_delete="SET NULL",
        related_name="product_vendor_entries",
        description="Vendor UoM",
        hint="Unit of measure used by the vendor. Price is per this UoM. Leave empty to use product's base UoM.",
    )

    # === Pricing ===
    price = Monetary(
        default=0.0,
        required=True,
        description="Price",
        currency_field="currency",
    )
    # What the vendor quotes in. Required, defaulting to the company's currency — which is
    # what every consumer already read a blank as, so nothing that prices from this changes;
    # it only stops a blank price rendering as a bare number.
    currency = ManyToOne(
        "Currency",
        on_delete="RESTRICT",
        related_name="product_vendor_entries",
        description="Currency",
        required=True,
        default=lambda self: get_company_currency(self),
    )

    # === Conditions ===
    min_qty = Float(
        default=1.0,
        precision="vendor_uom__rounding",
        description="Min. Quantity",
        hint=(
            "Smallest quantity the vendor supplies at this price. Nothing below the "
            "lowest minimum on the product can be purchased at all."
        ),
        # The vendor sells in THEIR unit (a box of 12), so the threshold is read in it.
        suffix_field="vendor_uom",
    )
    lead_time = Integer(
        default=0,
        description="Lead Time (Days)",
        hint="Number of days from order to delivery",
    )

    # === Validity ===
    date_start = Date(
        description="Start Date",
        hint="Price is valid from this date",
    )
    date_end = Date(
        description="End Date",
        hint="Price is valid until this date",
    )

    # === Ordering ===
    sequence = Integer(
        default=10,
        description="Sequence",
    )

    # === Company ===
    company = ManyToOne(
        "Company",
        on_delete="CASCADE",
        related_name="product_vendor_entries",
        description="Company",
    )

    # === Last Purchase ===
    # What was actually paid, beside what was agreed. Confirmed order lines ARE the price
    # history, so this reads them rather than keeping a second copy that could disagree —
    # a buyer sees the drift without the agreed price being overwritten.
    last_purchase_price = Monetary(
        description="Last Purchase Price",
        hint="Net unit price on this vendor's most recent confirmed order for the product, per this line's unit",
        currency_field="last_purchase_currency",
        calculate="compute_last_purchase",
        store=False,
    )
    last_purchase_currency = ManyToOne(
        "Currency",
        related_name="product_vendor_last_purchases",
        description="Last Purchase Currency",
        calculate="compute_last_purchase",
        store=False,
        on_delete="SET NULL",
    )
    last_purchase_date = Date(
        description="Last Purchased",
        calculate="compute_last_purchase",
        store=False,
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("vendor", "product", "product_variant", "vendor_uom")
    async def compute_last_purchase(self):
        """The latest confirmed purchase each entry describes — for the page in two queries.

        An entry pinned to a variant reads that variant's purchases; a product-level one reads
        any variant's. The price is per the entry's own unit, so it compares with `price`.
        """
        for record in self:
            record.last_purchase_price = 0.0
            record.last_purchase_currency = None
            record.last_purchase_date = None
        entries = [r for r in self if r.vendor_id and r.product_id]
        if not entries:
            return
        Line = get_model("PurchaseOrderLine")
        newest = (
            await Line.filter(
                Q(order__vendor__in=sorted({r.vendor_id for r in entries}))
                & Q(product_variant__product__in=sorted({r.product_id for r in entries}))
                & Q(order__state__in=["Purchase Order", "Done"])
                & Q(display_type="Product")
            )
            .order_by()
            .annotate(last_id=Max("id"))
            .group_by("order__vendor__id", "product_variant__id")
            .all()
        )
        ids = [row.get("last_id") for row in newest if row.get("last_id")]
        if not ids:
            return
        lines = await Line.filter(id__in=ids).prefetch_related(
            "order", "order__currency", "product_variant", "uom"
        ).all()
        by_key = {}
        for line in lines:
            key = (line.order.vendor_id, line.product_variant.product_id)
            by_key.setdefault(key, []).append(line)

        await self.fetch_related("vendor_uom", "product", "product__uom")
        for record in entries:
            candidates = [
                line for line in by_key.get((record.vendor_id, record.product_id), [])
                if not record.product_variant_id or line.product_variant_id == record.product_variant_id
            ]
            if not candidates:
                continue
            line = max(candidates, key=lambda l: (_as_date(l.order.date) or date.min, l.id))
            price_uom = record.vendor_uom or record.product.uom
            record.last_purchase_price = _net_price_in(line, price_uom)
            record.last_purchase_currency = line.order.currency
            record.last_purchase_date = line.order.date

    # =========================================================================
    # VALIDATION
    # =========================================================================

    @Model.validate("vendor_uom", "product")
    async def validate_vendor_uom_category(self):
        """Ensure vendor_uom is compatible with product's base UoM (same category)."""
        if not self.vendor_uom or not self.product:
            return
        await self.fetch_related("vendor_uom", "product")
        await self.product.fetch_related("uom")
        product_uom = self.product.uom
        if not product_uom:
            return
        if not await self.vendor_uom.is_compatible(product_uom):
            await self.vendor_uom.fetch_related("category")
            await product_uom.fetch_related("category")
            vendor_cat = self.vendor_uom.category.name if self.vendor_uom.category else "No Category"
            product_cat = product_uom.category.name if product_uom.category else "No Category"
            raise UserError(
                t(
                    "Vendor UoM '{vendor_uom_name}' ({vendor_cat}) is not compatible with "
                    "product UoM '{product_uom_name}' ({product_cat}). "
                    "Please select a UoM from the same category.",
                    vendor_uom_name=self.vendor_uom.name,
                    vendor_cat=vendor_cat,
                    product_uom_name=product_uom.name,
                    product_cat=product_cat,
                )
            )

    # =========================================================================
    # LOOKUP METHODS
    # =========================================================================

    async def get_best_vendor(cls, product, quantity=1.0, as_of_date=None, vendor=None, product_variant=None):
        """Find the best matching vendor pricelist entry for a product.

        Priority: variant-specific over product-level, then sequence ASC,
        highest qualifying min_qty, lowest price.

        Returns:
            ProductVendor instance or None
        """
        return (
            await cls.best_entries(
                [{"product": product, "quantity": quantity, "as_of_date": as_of_date,
                  "vendor": vendor, "product_variant": product_variant}]
            )
        )[0]

    async def best_entries(cls, requests: list) -> list:
        """`get_best_vendor` for many requests at once — ONE query, one answer per request.

        Each request is `{product, quantity, as_of_date, vendor, product_variant}` (records or
        ids; `vendor`/`product_variant`/`as_of_date` optional). A page of purchase lines asks
        this once instead of once per line — a 500-line import was 500 lookups, three times
        over. The ranking is the same function either way, so one line and a page of them
        cannot price differently.
        """
        def _id(value):
            return value if value is None or isinstance(value, int) else value.id

        today = None
        wanted = []
        for request in requests:
            product_id = _id((request or {}).get("product"))
            if not product_id:
                wanted.append(None)
                continue
            wanted.append({
                "product": product_id,
                "vendor": _id(request.get("vendor")),
                "variant": _id(request.get("product_variant")),
                "quantity": request.get("quantity") or 1.0,
                "on": _as_date(request.get("as_of_date")) or today or (today := await company_today()),
            })
        live = [w for w in wanted if w]
        if not live:
            return [None] * len(requests)

        filters = Q(product__in=sorted({w["product"] for w in live}))
        filters &= Q(min_qty__lte=max(w["quantity"] for w in live))
        if all(w["vendor"] for w in live):
            filters &= Q(vendor__in=sorted({w["vendor"] for w in live}))
        # The page's whole date span; each request's own date is applied per request below.
        filters &= Q(date_start__isnull=True) | Q(date_start__lte=max(w["on"] for w in live))
        filters &= Q(date_end__isnull=True) | Q(date_end__gte=min(w["on"] for w in live))
        entries = (
            await cls.filter(filters)
            .prefetch_related("vendor", "vendor_uom")
            .order_by("sequence ASC", "min_qty DESC", "price ASC")
            .all()
        )
        by_product = {}
        for entry in entries:
            by_product.setdefault(entry.product_id, []).append(entry)

        answers = []
        for w in wanted:
            if w is None:
                answers.append(None)
                continue
            candidates = [
                entry for entry in by_product.get(w["product"], [])
                if entry.min_qty <= w["quantity"]
                and (not w["vendor"] or entry.vendor_id == w["vendor"])
                and (entry.date_start is None or _as_date(entry.date_start) <= w["on"])
                and (entry.date_end is None or _as_date(entry.date_end) >= w["on"])
            ]
            answers.append(_ranked_first(candidates, w["variant"]))
        return answers

    async def get_supply_floor(cls, product, as_of_date=None, vendor=None, product_variant=None):
        """The smallest quantity this product can be bought in, and the line that sets it.

        `get_best_vendor` only considers lines whose `min_qty` the demand actually reaches,
        so it answers None for two situations a caller has to tell apart: nothing is set up
        at all, or something is set up and the quantity being bought sits below its terms.
        Reporting the second as the first tells a user to add the vendor they already added.

        This ignores the demanded quantity and returns the cheapest entry point on offer —
        the floor. None means there is genuinely no vendor for the product.

        Returns:
            ProductVendor instance with the lowest min_qty, or None
        """
        if as_of_date is None:
            as_of_date = await company_today()

        ProductVendor = get_model("ProductVendor")

        filters = Q(product=product)

        if vendor:
            filters = filters & Q(vendor=vendor)

        # A line pinned to another variant supplies that variant, not this one.
        if product_variant:
            variant_id = product_variant if isinstance(product_variant, int) else product_variant.id
            filters = filters & (Q(product_variant__isnull=True) | Q(product_variant=variant_id))

        # Date validity
        filters = filters & (Q(date_start__isnull=True) | Q(date_start__lte=as_of_date))
        filters = filters & (Q(date_end__isnull=True) | Q(date_end__gte=as_of_date))

        return await (
            ProductVendor.filter(filters)
            .prefetch_related("vendor", "vendor_uom")
            .order_by("min_qty ASC", "sequence ASC", "price ASC")
            .first()
        )

    async def floor_description(self):
        """This line's minimum as a user reads it — "50 Units", in the vendor's own unit.

        `min_qty` is quoted in the vendor's UoM (a box of 12), so a bare number in a message
        would be ambiguous about which unit it counts.
        """
        await self.fetch_related("vendor_uom", "product")
        uom = self.vendor_uom
        if not uom and self.product:
            await self.product.fetch_related("uom")
            uom = self.product.uom
        rendered = f"{self.min_qty:g}"
        return f"{rendered} {uom.name}" if uom else rendered

    async def get_vendor_price(cls, product, vendor, quantity=1.0, as_of_date=None, product_variant=None):
        """Get the price from a specific vendor for a product.

        Returns:
            (price, currency, vendor_uom) tuple, or (None, None, None) if no match
        """
        entry = await cls.get_best_vendor(
            product=product,
            quantity=quantity,
            as_of_date=as_of_date,
            vendor=vendor,
            product_variant=product_variant,
        )
        if entry:
            await entry.fetch_related("currency", "vendor_uom")
            return entry.price, entry.currency, entry.vendor_uom
        return None, None, None

    # =========================================================================
    # LEARNING FROM CONFIRMED ORDERS
    # =========================================================================

    async def learn_from_orders(cls, orders):
        """Record what confirmed purchase orders say about their vendors' prices.

        Governed per company by `purchase_vendor_price_learning`:

        * **Add New Vendors** — a vendor bought from with no price line for the product (or
          for the ordered variant) gets one, at the order's net price, currency and unit.
        * **Add and Update Prices** — also moves the price on the line the order was priced
          from, when the order paid something else.

        A learned line never changes which vendor is chosen automatically: it is sequenced
        after the product's existing lines. It sets no minimum (`min_qty` 0) — a purchase
        says what was bought, not what the vendor will sell, and a minimum is also the floor
        an order cannot be confirmed below. A line priced from an agreement teaches nothing
        (the agreement is the contract), and a date-bounded or other-currency line is never
        rewritten: those are negotiated terms, not a running price.

        Idempotent — confirming the same order again finds the line it added, at the price
        it already holds. Each order gets one note naming what changed.
        """
        Configuration = get_model("Configuration")
        Line = get_model("PurchaseOrderLine")
        modes = {}
        for order in orders:
            if order.company_id not in modes:
                modes[order.company_id] = await Configuration.get_config(
                    "purchase_vendor_price_learning", order.company_id
                )
        orders = [o for o in orders if o.vendor_id and modes.get(o.company_id) != "Off"]
        if not orders:
            return

        lines = await Line.filter(
            Q(order__in=[o.id for o in orders]) & Q(display_type="Product")
            & Q(product_variant__isnull=False) & Q(agreement_line__isnull=True)
        ).prefetch_related(
            "order", "order__currency", "uom", "product_variant", "product_variant__product",
            "product_variant__product__uom",
        ).order_by("order ASC", "sequence ASC", "id ASC").all()
        lines = [l for l in lines if l.unit_price > 0 and l.product_variant.product_id]
        if not lines:
            return

        product_ids = sorted({l.product_variant.product_id for l in lines})
        existing = await cls.filter(Q(product__in=product_ids)).prefetch_related(
            "vendor_uom", "currency"
        ).all()
        by_product = {}
        for entry in existing:
            by_product.setdefault(entry.product_id, []).append(entry)
        priced_from = await Line._page_vendor_entries(lines)

        added, updated = {}, {}
        for line, matched in zip(lines, priced_from):
            order = line.order
            variant = line.product_variant
            product = variant.product
            entries = by_product.setdefault(product.id, [])
            own = [
                e for e in entries
                if e.vendor_id == order.vendor_id
                and (not e.product_variant_id or e.product_variant_id == variant.id)
            ]
            if not own:
                price_uom = line.uom or product.uom
                expected, ordered_on = _as_date(order.expected_date), _as_date(order.date)
                lead = (expected - ordered_on).days if expected and ordered_on else 0
                entry = (await cls.create(
                    vendor=order.vendor_id,
                    product=product.id,
                    product_variant=variant.id if product.has_variants else None,
                    vendor_uom=price_uom.id if price_uom and product.uom and price_uom.id != product.uom.id else None,
                    price=_net_price_in(line, price_uom),
                    currency=order.currency_id,
                    min_qty=0.0,
                    lead_time=max(lead, 0),
                    sequence=max((e.sequence for e in entries), default=0) + 1,
                ))[0]
                entries.append(entry)
                added.setdefault(order.id, []).append(variant.display_name)
                continue

            if modes[order.company_id] != "Add and Update Prices":
                continue
            # The ranking falls back to ANY entry when nothing fits better — one pinned to
            # another variant prices that variant, and is never this order's to rewrite.
            if not matched or matched.vendor_id != order.vendor_id:
                continue
            if matched.product_variant_id and matched.product_variant_id != variant.id:
                continue
            if matched.date_start or matched.date_end or matched.currency_id != order.currency_id:
                continue
            price_uom = matched.vendor_uom or product.uom
            net = _net_price_in(line, price_uom)
            if money_is_zero(net - matched.price, order.currency):
                continue
            await matched.update(price=net)
            updated.setdefault(order.id, []).append(variant.display_name)

        Message = get_model("Message")
        for order in orders:
            parts = []
            if added.get(order.id):
                parts.append(t(
                    "Added this vendor's price for {products}.",
                    products=summarize_list(added[order.id]),
                ))
            if updated.get(order.id):
                parts.append(t(
                    "Updated this vendor's price for {products} to what this order paid.",
                    products=summarize_list(updated[order.id]),
                ))
            if not parts:
                continue
            await Message.create_message(
                body=" ".join(parts),
                subject=t("Vendor prices updated"),
                author=None,
                message_type="Note",
                model="PurchaseOrder",
                document=order.id,
                contacts=[],
                attachments=[],
            )
