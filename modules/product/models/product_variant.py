# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from ._variant_sync import variant_sync_guard



def _effective_image(variant):
    """The variant's own image, else its product's — the one answer behind `display_image` and
    `get_display_image`. Expects `product` fetched."""
    if variant.image:
        return variant.image
    return variant.product.image if variant.product else None

class ProductVariant(Model):
    """
    A specific variant of a product defined by attribute values.
    e.g., T-Shirt (Red, Large) or T-Shirt (Blue, Small)

    The base Product acts as a template. ProductVariant represents
    the actual sellable/purchasable item with specific attributes.
    """

    _verbose_name = "Product"
    _name_field = "name"
    _track = True
    _order_by = ["product ASC", "id ASC"]

    active = Boolean(default=True, description="Active")
    product = ManyToOne(
        "Product",
        related_name="variants",
        required=True,
        description="Product Template",
        on_delete="CASCADE",
        hint="The base product this variant belongs to",
    )

    # Variant-specific identifiers
    default_code = Char(
        max_length=100,
        description="SKU",
        hint="Unique code for this variant (auto-generated if empty)",
        searchable=True,
    )
    barcode = Char(
        max_length=100,
        description="Barcode",
        hint="Unique barcode for this variant",
        searchable=True,
    )

    # Attribute values that define this variant
    attribute_values = ManyToMany(
        "ProductAttributeValue",
        related_name="variants",
        through="FkVariantAttributeValue",
        description="Attribute Values",
    )

    # Canonical signature of the attribute-value combination (sorted value ids, "" for the
    # default variant). Indexed for fast "find the variant for this combination" lookups —
    # `get_or_create_variant` queries it to resolve/resurrect a variant rather than scanning
    # every row. It is deliberately NOT unique: uniqueness (one live variant per combination)
    # is enforced in code by resurrecting the archived match instead of inserting a duplicate,
    # and archived rows legitimately keep their signature so the same combination can recur.
    combination_signature = Char(
        max_length=255,
        index=True,
        store=True,
        calculate="calc_combination_signature",
        clone=False,
        track=False,
        description="Combination Signature",
    )

    # No per-variant "extra" deltas. A variant's SALE price is the product base plus the
    # surcharges of its attribute values (ProductAttributeValue.price_extra) — the composable
    # model — with anything bespoke handled by a pricelist; there is no per-variant sale field.
    # A variant's COST is an absolute per-variant value (`cost_price` below), because — unlike
    # sale price — there is no attribute-level or pricelist mechanism for cost.

    # Reference to currency (from product)
    currency = ManyToOne(
        "Currency",
        related_name="product_variants",
        description="Currency",
        on_delete="SET NULL",
        related_field="product__currency",
        store=False,
    )

    # Related fields from product template (writable - changes propagate back to template)
    category = ManyToOne(
        "ProductCategory",
        related_name="product_variants",
        description="Product Category",
        on_delete="RESTRICT",
        related_field="product__category",
        store=False,
        readonly=False,
    )
    uom = ManyToOne(
        "UoM",
        related_name="product_variants",
        description="Unit of Measure",
        on_delete="SET NULL",
        related_field="product__uom",
        store=False,
        readonly=False,
    )
    async def stock_uom(self):
        """The UoM this variant's stock is counted in.

        One variant, one stocking unit — `StockLevel.quantity` and
        `StockReservation.quantity` are always in it. Documents may express demand in any
        compatible unit (a BoM line in grams, a sale line in dozens), so every figure that
        crosses between a document and stock has to be converted. `to_stock_uom` /
        `from_stock_uom` are that conversion; use them rather than passing a document
        quantity into a stock API, which silently reserves a twelfth of a dozen.
        """
        await self.fetch_related("product")
        if not self.product:
            return None
        await self.product.fetch_related("uom")
        return self.product.uom

    async def to_stock_uom(self, qty, from_uom):
        """Convert `qty`, expressed in `from_uom`, into this variant's stocking unit."""
        if not qty:
            return qty or 0
        stock = await self.stock_uom()
        if not from_uom or not stock or from_uom.id == stock.id:
            return qty
        return await from_uom.convert(qty, stock, round_result=False)

    async def from_stock_uom(self, qty, to_uom):
        """Convert `qty`, expressed in this variant's stocking unit, into `to_uom`."""
        if not qty:
            return qty or 0
        stock = await self.stock_uom()
        if not to_uom or not stock or to_uom.id == stock.id:
            return qty
        return await stock.convert(qty, to_uom, round_result=False)

    track_inventory = Boolean(
        description="Track Inventory",
        related_field="product__track_inventory",
        store=False,
        readonly=False,
    )
    allow_negative_stock = Boolean(
        description="Allow Negative Stock",
        related_field="product__allow_negative_stock",
        store=False,
        readonly=False,
    )
    sale_allowed = Boolean(
        description="Can be Sold",
        related_field="product__sale_allowed",
        store=False,
        readonly=False,
    )
    purchase_allowed = Boolean(
        description="Can be Purchased",
        related_field="product__purchase_allowed",
        store=False,
        readonly=False,
    )
    description = Text(
        description="Description",
        related_field="product__description",
        store=False,
        readonly=False,
    )
    # Editable from the variant form — the one an invoice line reaches — and written through
    # to the product: every variant of a product shares its classification.
    hs_code = Char(
        max_length=16,
        description="HS Code",
        hint="Harmonized System commodity code, shared by every variant of the product.",
        related_field="product__hs_code",
        store=False,
        readonly=False,
    )
    supply_type = Selection(
        choices=["Goods", "Services"],
        description="Supply Type",
        hint="Goods or services, shared by every variant of the product.",
        related_field="product__supply_type",
        store=False,
        readonly=False,
    )
    company = ManyToOne(
        "Company",
        related_name="product_variants",
        description="Company",
        on_delete="CASCADE",
        related_field="product__company",
        store=False,
    )
    tags = ManyToMany(
        "ProductTag",
        related_name="product_variants",
        description="Tags",
        related_field="product__tags",
        store=False,
        readonly=False,
    )

    # Base SALE price mirrored read-only from the product; the variant's effective list price
    # (base + attribute surcharges) is resolved by get_sale_price().
    sale_price = Monetary(
        description="Base Sale Price",
        currency_field="currency",
        related_field="product__sale_price",
        store=False,
    )
    # Per-variant COST — a real stored value, NULL means "inherit the product's cost". Named
    # `cost` (not `cost_price`) so it is NOT a shared column with Product.cost_price and therefore
    # is never seeded/overwritten by the template mirror (_mirrored_variant_fields) — the override
    # stays independent. Under Standard this IS the variant's cost; under Average/FIFO (added by
    # the inventory module) it is the initial seed until receipts exist, after which the
    # inventory extension's maintained `average_cost`/layers supersede it (see get_cost_price
    # there). The `average_cost` field and costing-method awareness live in the inventory module
    # — they depend on ProductCategory.costing_method and CostLayer, which the base product
    # module knows nothing about.
    #
    # Company-scoped, like the product's `cost_price` it overrides: each company sets its own
    # cost. It was a single shared figure, and the single-variant sync copies the template's
    # cost into it — so one company editing its cost changed every other company's (and, under
    # Standard costing, revalued their stock). Nullable because blank is a fact here, not 0:
    # blank inherits the product's cost for that company, and 0 is a real cost.
    cost = Monetary(
        required=False,
        nullable=True,
        company_scoped=True,
        description="Cost",
        currency_field="currency",
        hint="Unit cost for this variant. Leave blank to inherit the product's cost. Under "
        "Average/FIFO this is the initial cost until stock is received, then it is maintained "
        "automatically.",
    )

    # Variant-specific image (optional - falls back to product image)
    image = File(
        description="Variant Image",
        public=True,
        hint="Leave empty to show the product's image for this variant.",
    )
    # The image the variant is SHOWN with: its own, else the product's. Generated variants
    # carry no image of their own, so a list or card bound to `image` showed every one of them
    # blank. Display surfaces bind this; the form edits `image`.
    display_image = File(
        description="Image",
        public=True,
        store=False,
        calculate="compute_display_image",
    )

    @Model.calculate("image", "product__image")
    async def compute_display_image(self):
        await self.fetch_related("product")
        for record in self:
            record.display_image = _effective_image(record)

    # Weight/volume overrides
    weight = Float(
        default=0.0,
        precision=3,
        description="Weight",
        hint="Weight override for this variant",
    )
    volume = Float(
        default=0.0,
        precision=3,
        description="Volume",
        hint="Volume override for this variant",
    )

    # Name from product template
    name = Char(
        max_length=255,
        description="Name",
        related_field="product__name",
        store=True,
    )

    @Model.validate("barcode")
    async def validate_barcode_unique(self):
        """A barcode must identify exactly one variant. The scan resolver takes the FIRST
        variant matching a scanned code (`ProductVariant.filter(barcode=…).first()`), so two
        variants sharing a barcode make every scan of it ambiguous — the "same barcode on
        multiple products" bug. Enforced in code (the module's convention — no DB unique
        constraint), skipping blanks (a variant with no barcode is normal and unconstrained)."""
        code = (self.barcode or "").strip()
        if not code:
            return
        dup = await get_model("ProductVariant").filter(barcode=code, id__neq=self.id).first()
        if dup:
            await dup.get_display_name()
            raise ValidationError(
                t(
                    "Barcode '{code}' is already assigned to '{other}'. A barcode must be unique.",
                    code=code,
                    other=dup.display_name or dup.name,
                )
            )

    @Model.calculate("attribute_values")
    async def calc_combination_signature(self):
        """Sorted attribute-value ids joined — the canonical identity of this variant's
        combination. Empty string for the default (no-attribute) variant. Recomputes whenever
        the attribute values change, so it stays an accurate lookup key."""
        for record in self:
            ids = sorted(av.id for av in (record.attribute_values or []))
            record.combination_signature = ":".join(str(i) for i in ids)

    async def get_display_name(self) -> str:
        """Return the variant's display name — product/variant name + attribute values,
        optionally prefixed with a `[code]`.

        It also populates ``record.display_name`` on each record in the set, so both call
        styles work: ``name = await v.get_display_name()`` (the getter its name promises)
        AND ``await v.get_display_name(); use v.display_name``. For a multi-record set the
        return value is the last record's name; read each ``record.display_name`` instead.
        """
        result = None
        for record in self:
            await record.fetch_related("attribute_values", "product")

            # Build name with attributes, labelled by attribute name:
            #   "Variant Test (Color : Black, Upholstery : Full Mesh)"
            base_name = record.name or "New Variant"
            if record.attribute_values:
                for v in record.attribute_values:
                    await v.fetch_related("attribute")
                value_names = [
                    f"{v.attribute.name} : {v.name}" if v.attribute else v.name
                    for v in record.attribute_values
                ]
                full_name = f"{base_name} ({', '.join(value_names)})"
            else:
                full_name = base_name

            code = record.default_code or (record.product and record.product.default_code)
            record.display_name = f"[{code}] {full_name}" if code else full_name
            result = record.display_name
        return result

    async def action_view_product(self):
        """Open the template this variant belongs to."""
        from fullfinity.engine.action_builder import get_action

        return await get_action(model="Product", record_id=self.product_id)

    async def get_display_image(self):
        """The variant's effective image attachment id — the variant's own image, or the
        product's image when the variant has none. Returns None when neither is set (the
        caller renders a placeholder). Mirrors get_display_name's per-record convention;
        for a multi-record set it returns the last record's value."""
        result = None
        await self.fetch_related("product")
        for record in self:
            result = _effective_image(record)
        return result

    async def get_sale_price(self):
        """List price = product base + the surcharges of this variant's attribute values.

        The composable pricing model: each chosen attribute value may carry a `price_extra`
        (e.g. "XL" +3, "Red" +5); the variant's list price is the sum. Bespoke per-SKU pricing
        is a pricelist concern, not a field here.
        """
        await self.fetch_related("product", "attribute_values")
        if not self.product:
            return 0
        return await self.product.list_price_for_combination(self.attribute_values or [])

    async def price_in(self, price, currency, company_id=None, as_of_date=None):
        """`price` — read off this variant in the PRODUCT's currency — expressed in `currency`.

        Every document that takes a product's own price has to answer this, because the two
        need not agree: the product carries a list price in the currency it was priced in, and
        an order, subscription or invoice carries its own. Pairing them unconverted is not a
        rounding difference — it is the same number asserting a different amount, and the
        document's total, its taxes and everything raised from it inherit that.

        Returns the price unchanged when the currencies match, when the product has no
        currency to convert from, or on a database with no exchange-rate machinery at all
        (invoicing absent, so nothing is multi-currency). A missing RATE raises, naming the
        currency and where to add one: this is a figure someone will be charged, and quoting
        an unconverted one is the failure being removed rather than a degradation worth
        having. A display surface that must render regardless passes `required_rate=False`
        through its own caller, as the storefront does.
        """
        from fullfinity.engine.currency_convert import amount_in

        await self.fetch_related("product")
        return await amount_in(
            price,
            self.product.currency_id if self.product else None,
            currency,
            company_id=company_id,
            as_of_date=as_of_date,
        )

    async def get_sale_price_in(self, currency, company_id=None, as_of_date=None):
        """This variant's list price, expressed in `currency`. See `price_in`."""
        return await self.price_in(
            await self.get_sale_price(), currency, company_id, as_of_date
        )

    async def get_cost_price_in(self, currency, company_id=None, as_of_date=None):
        """This variant's unit cost, expressed in `currency`. See `price_in`.

        A cost snapshot needs this as much as a price does: margin is revenue MINUS cost, so
        a cost left in the product's currency beside revenue in the document's does not
        produce a slightly wrong margin — it subtracts two different units of account.
        """
        return await self.price_in(
            await self.get_cost_price(), currency, company_id, as_of_date
        )

    async def seed_cost(self):
        """The user-set cost for this variant: its own `cost`, else the product's cost_price —
        both as the company in force reads them (each is company-scoped).

        A blank `cost` (None) inherits the product's cost; a set one, 0 included, is the
        variant's own.
        """
        if self.cost is not None:
            return self.cost
        await self.fetch_related("product")
        return (self.product.cost_price) if self.product else 0

    async def get_cost_price(self):
        """The variant's unit cost — its own `cost`, else the product's cost_price.

        This base (product-module) resolution knows nothing about costing methods or valuation
        layers; the inventory module OVERRIDES this to add Average/FIFO awareness (it owns
        ProductCategory.costing_method and CostLayer). Consumers always call this same method.
        """
        return await self.seed_cost()

    async def name_search(cls, term=None, limit=5, filters=None, operator="icontains"):
        """An EXACT lookup — an imported value, a pasted display name — resolves a variant by
        its code or barcode: "[IP004-V2] iPhone 14 Pro" (the display name) or "IP004-V2".

        A typed search needs nothing here: the code, barcode and name are declared searchable,
        and every word of "[IP004-V2] iPhone 14 Pro" already finds its variant through them.
        """
        import re

        if not term or operator != "eq":
            return await super().name_search(term=term, limit=limit, filters=filters, operator=operator)
        bracket_match = re.match(r"\[([^\]]+)\]", term.strip())
        if bracket_match:
            code = bracket_match.group(1)
            exact = Q(default_code=code) | Q(barcode=code)
        else:
            exact = Q(default_code=term) | Q(barcode=term) | Q(product__name=term)
        filters = (filters & exact) if filters else exact
        return await super().name_search(limit=limit, filters=filters)

    async def create(cls, records):
        """
        Override create to:
        1. Auto-create Product template if 'product' not provided (bidirectional)
        2. Merge with existing default variant if product already has one
        3. Auto-generate variant_code if not provided

        When 'product' is omitted, template-level fields (related_field on this model,
        or fields not defined here at all) are extracted and used to create a Product.
        This is fully dynamic — custom modules adding fields to Product automatically
        flow through without needing to maintain a hardcoded list.

        When 'product' IS provided and that product already has a single default
        variant (no attribute values), the existing variant is updated instead of
        creating a duplicate. This supports the pattern where YAML defines
        both Product and ProductVariant explicitly.
        """
        Product = get_model("Product")

        merged = []
        to_create = []

        for record in records:
            if not isinstance(record, dict):
                to_create.append(record)
                continue

            if "product" not in record:
                # No product template — auto-create one.
                # Forward fields that belong to the Product template:
                #   - Fields not defined on ProductVariant at all (e.g. default_code) and
                #     related_field-backed fields (e.g. name, category) are MOVED to the
                #     template (popped) — the variant reads them back through the relation.
                #   - Fields that are independent stored columns on BOTH models (default_code,
                #     barcode, image, active, + any custom shared field) are COPIED to the
                #     template while staying on the variant. This mirror set is the same one
                #     Product.create uses to seed the default variant, so both directions stay
                #     symmetric and custom-field-safe with no hand-maintained list here.
                shared_fields = set(Product._mirrored_variant_fields())
                template_data = {}
                for key in list(record.keys()):
                    if key in ("identifier", "apply_once"):
                        continue
                    field_obj = cls._fields.get(key)
                    if field_obj is None or field_obj.related_field:
                        template_data[key] = record.pop(key)
                    elif key in shared_fields:
                        template_data[key] = record[key]  # copy, don't pop — keep on variant too

                product = await Product.create(ctx={"skip_default_variant": True}, **template_data)
                record["product"] = product[0]
                to_create.append(record)
            elif (getattr(record, "_ctx", None) or {}).get("skip_variant_merge"):
                # On-the-fly variant creation (the product configurator resolving a
                # Dynamic combination): never fold into the template's default variant,
                # even when one is still active — this must become its own variant.
                to_create.append(record)
            else:
                # Product specified — check for existing default variant to merge
                product_val = record["product"]
                product_id = product_val.id if hasattr(product_val, "id") else product_val
                existing = await cls.filter(product=product_id).first()
                if existing:
                    await existing.fetch_related("attribute_values")
                    if not existing.attribute_values:
                        # Merge into existing default variant
                        update_vals = {k: v for k, v in record.items() if k != "product"}
                        if update_vals:
                            await existing.update(**update_vals)
                        merged.append(existing)
                        continue
                to_create.append(record)

        result = await super().create(to_create) if to_create else RecordList()

        for instance in result:
            if not instance.default_code:
                await instance.fetch_related("product", "attribute_values")

                if instance.product:
                    # Generate code: PRODUCT_CODE-VALUE1-VALUE2
                    base_code = instance.product.default_code or str(instance.product.id)

                    if instance.attribute_values:
                        value_codes = [v.name[:3].upper() for v in instance.attribute_values]
                        variant_code = f"{base_code}-{'-'.join(value_codes)}"
                    else:
                        variant_code = f"{base_code}-V{instance.id}"

                    await instance.update(default_code=variant_code)

        # Combine merged and newly created instances
        if merged:
            return RecordList(list(merged) + list(result))
        return result

    async def delete(cls, records):
        """Cascade to the template when its last variant is removed.

        A product template with no variants is a meaningless orphan, so once the last
        variant of a product is deleted the template is deleted with it — keeping the
        "every product has at least one variant" invariant true on deletion as well as
        at creation. (Deleting the product itself already CASCADEs to its variants.)
        Archived variants do not count — a template left with only archived variants is
        removed too (the cascade takes those archived variants with it).
        """
        Product = get_model("Product")

        # Capture the affected templates before their variants are gone.
        product_ids = set()
        for record in records:
            await record.fetch_related("product")
            if record.product:
                product_ids.add(record.product.id)

        result = await super().delete(records)

        # Drop any template left with no ACTIVE variants.
        for product_id in product_ids:
            still_has_variant = await cls.filter(product=product_id).first()
            if not still_has_variant:
                product = await Product.filter(id=product_id).first()
                if product:
                    await product.delete()

        return result

    async def update(cls, records, **vals):
        """Push shared-field edits up to the template for a SINGLE-variant product.

        The mirror between a template and its lone variant must stay live in both
        directions (see Product.update for the downward half). Only a variant that is
        the ONLY variant of its product syncs up — a multi-variant product's variants
        keep their own values. The `_variant_sync` ctx guard stops the template's own
        update from echoing back down.
        """
        result = await super().update(records, **vals)

        if not variant_sync_guard.get():
            Product = get_model("Product")
            pairs = [(vf, pf) for (vf, pf) in Product._single_variant_sync_pairs() if vf in vals]
            if pairs:
                for record in records:
                    await record.fetch_related("product")
                    product = record.product
                    if product and await cls.filter(product=product).count() == 1:
                        sync_vals = {pf: vals[vf] for (vf, pf) in pairs}
                        token = variant_sync_guard.set(True)
                        try:
                            await product.update(**sync_vals)
                        finally:
                            variant_sync_guard.reset(token)

        return result


class FkVariantAttributeValue(Model):
    """Junction table for ProductVariant <-> ProductAttributeValue"""

    variant = ManyToOne(
        "ProductVariant",
        related_name="variant_attribute_links",
        on_delete="CASCADE",
    )
    attribute_value = ManyToOne(
        "ProductAttributeValue",
        related_name="variant_links",
        on_delete="CASCADE",
    )

    async def create(cls, records):
        """Recompute the variant's attribute-derived stored fields (its combination
        signature) after linking a value. Junction rows are written directly here — via the
        M2M API's link/replace AND by seed data that creates FkVariantAttributeValue records —
        neither of which recomputes the parent otherwise, so a variant seeded this way would
        keep a stale signature."""
        result = await super().create(records)
        await cls._resync_variants(result)
        return result

    async def delete(cls, records):
        """Recompute the (surviving) variants' signatures after unlinking values."""
        Variant = get_model("ProductVariant")
        variant_ids = set()
        for record in records:
            await record.fetch_related("variant")
            if record.variant:
                variant_ids.add(record.variant.id)
        result = await super().delete(records)
        for variant_id in variant_ids:
            variant = await Variant.filter(id=variant_id).first()
            if variant:
                await variant._recompute_stored_calcs_for_relation("attribute_values")
        return result

    async def _resync_variants(cls, links):
        Variant = get_model("ProductVariant")
        seen = set()
        for link in links:
            await link.fetch_related("variant")
            if link.variant and link.variant.id not in seen:
                seen.add(link.variant.id)
                variant = await Variant.filter(id=link.variant.id).first()
                if variant:
                    await variant._recompute_stored_calcs_for_relation("attribute_values")
