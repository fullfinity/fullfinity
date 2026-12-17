# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float


class MaintenancePartLine(Model):
    """A spare part consumed on a maintenance request.

    Unlike a sales/field-service line this is purely internal — parts are drawn from
    stock and used up on the equipment, so there is no price, tax or invoicing, only a
    cost. When the request reaches a closing stage the part is moved out of stock into
    the warehouse's virtual Maintenance location, exactly as manufacturing consumes
    components.
    """

    _verbose_name = "Maintenance Part"
    _name_field = "description"
    _order_by = ["sequence ASC", "id ASC"]

    request = ManyToOne(
        "MaintenanceRequest",
        related_name="part_lines",
        required=True,
        description="Request",
        on_delete="CASCADE",
    )
    sequence = Integer(default=10, description="Sequence")

    product_variant = ManyToOne(
        "ProductVariant",
        related_name="maintenance_part_lines",
        required=True,
        description="Part",
        on_delete="RESTRICT",
    )
    description = Char(
        max_length=255,
        description="Description",
        calculate="compute_from_part",
        store=True,
        readonly=False,
    )

    quantity = Float(
        default=1.0,
        description="Qty",
        precision="uom__rounding",
        suffix_field="uom",
    )
    uom = ManyToOne(
        "UoM",
        related_name="maintenance_part_lines",
        description="Unit of Measure",
        on_delete="RESTRICT",
        filter="Q(category=product_uom_category)",
        calculate="compute_from_part",
        store=True,
        readonly=False,
    )
    # The UoM picker beside it only offers units the product is actually
    # measured in, and a Q can only reach two relations deep from the record —
    # so the category is surfaced here for it to compare against.
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="maintenance_part_lines_product_uom_cat",
        description="Product UoM Category",
        related_field="product_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    lot = ManyToOne(
        "Lot",
        related_name="maintenance_part_lines",
        description="Lot/Serial",
        on_delete="SET NULL",
        hint="Lot or serial of the part, for tracked products.",
        filter="Q(product__variants=product_variant)",
    )

    unit_cost = Monetary(
        description="Unit Cost",
        currency_field="currency",
        calculate="compute_from_part",
        store=True,
        readonly=False,
    )
    subtotal = Monetary(
        description="Cost",
        calculate="compute_subtotal",
        store=True,
        currency_field="currency",
    )

    currency = ManyToOne(
        "Currency",
        related_name="maintenance_part_lines_currency",
        description="Currency",
        related_field="request__company__currency",
        store=False,
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="maintenance_part_lines_company",
        description="Company",
        related_field="request__company",
        store=False,
        on_delete="SET NULL",
    )

    # === Stock tracking ===
    move_done = Boolean(
        default=False,
        description="Stock Moved",
        clone=False,
        hint="Set once this part's stock movement has been recorded.",
    )
    transfer_move = ManyToOne(
        "TransferMove",
        related_name="maintenance_part_lines",
        description="Stock Move",
        on_delete="SET NULL",
        clone=False,
    )

    async def create(cls, records):
        result = await super().create(records)
        # A part added to a request that is ALREADY in a closing stage must be consumed
        # right away — the stage-change hook that normally consumes parts has already
        # fired. Delegates to the request's idempotent mover (skips already-moved lines).
        for line in result:
            await line.fetch_related("request", "request__stage")
            request = line.request
            if request and request.stage and request.stage.is_done:
                await request._execute_part_moves()
        return result

    @Model.calculate("quantity", "unit_cost", "request")
    async def compute_subtotal(self):
        for record in self:
            await record.fetch_related("request__company", "request__company__currency")
            rounding = 0.01
            company = record.request.company if record.request else None
            if company and company.currency:
                rounding = company.currency.rounding or 0.01
            record.subtotal = round_float(record.quantity * record.unit_cost, rounding=rounding)

    # =========================================================================
    # DERIVED FROM THE PART
    # =========================================================================
    # Picking a part decides what the line says, its unit and its unit cost. That is the
    # LINE's rule, so it holds on every path — the form, the API, an import, an assistant.
    # It used to be the form's product effect alone: a part added any other way had no unit
    # and cost 0, and the request's parts cost under-reported the job. Each value is the
    # caller's once given (editable computes); a change of part derives it again.

    @Model.calculate("product_variant", "request")
    async def compute_from_part(self):
        """The part's name, its unit, and its unit cost in this line's currency.

        In the currency this line is denominated in (the request's company), not the
        product's — they are set independently. Defensive, not a fix: a product's currency
        is company_scoped, defaulting to that same company's, so the conversion is normally
        a no-op. Maintenance has no document currency for them to differ over: no customer,
        no vendor quote, nothing billed. It stays because it costs one comparison and is
        correct the day someone prices a product in a currency their company does not book
        in. The company is the REQUEST's, not the acting user's: rates belong to the books
        the figure lands in.
        """
        lines = list(self)
        if not lines:
            return
        await self.fetch_related(
            "product_variant",
            "product_variant__product",
            "product_variant__product__uom",
            # The costing method the cost is read by.
            "product_variant__product__category",
            # What the variant's name is built from, loaded once for the page so naming
            # each part below reads what is already here.
            "product_variant__attribute_values",
            "product_variant__attribute_values__attribute",
            "request",
            "request__company",
            "request__company__currency",
        )
        for line in lines:
            variant = line.product_variant
            product = variant.product if variant else None
            if not product:
                line.description = line.description
                line.uom = line.uom
                line.unit_cost = line.unit_cost
                continue
            company = line.request.company if line.request else None
            line.description = await variant.get_display_name() or variant.name
            line.uom = product.uom
            line.unit_cost = await variant.get_cost_price_in(
                company.currency if company else None,
                company_id=company.id if company else None,
            )

    @Model.ui_effect("product_variant")
    async def on_product_change(self):
        """Clearing the part clears what it filled in — a part line that still names and
        costs the old part with an empty picker is what gets charged to the job. (Picking a
        part derives the line through `compute_from_part`, on every path.)"""
        if self.product_variant:
            return
        self.description = ""
        self.uom = None
        self.unit_cost = 0.0

    @Model.validate("quantity")
    async def validate_quantity(self):
        if (self.quantity) <= 0:
            raise UserError("Part quantity must be greater than zero.")

    @Model.validate("uom", "product_variant")
    async def validate_uom_category(self):
        if not self.uom or not self.product_variant:
            return
        await self.fetch_related("uom", "product_variant", "product_variant__product")
        product = self.product_variant.product
        if not product:
            return
        await product.fetch_related("uom")
        if not product.uom:
            return
        if not await self.uom.is_compatible(product.uom):
            raise UserError(
                t(
                    "UoM '{uom}' is not compatible with the part's unit of measure.",
                    uom=self.uom.name,
                )
            )

    async def get_qty_in_product_uom(self, qty: float = None) -> float:
        """Convert this line's quantity into the product's base UoM (stock levels are
        kept in base UoM)."""
        if qty is None:
            qty = self.quantity
        if qty == 0:
            return 0.0
        await self.fetch_related("uom", "product_variant", "product_variant__product")
        if not self.uom or not self.product_variant:
            return qty
        product = self.product_variant.product
        if not product:
            return qty
        await product.fetch_related("uom")
        if not product.uom or self.uom.id == product.uom.id:
            return qty
        return await self.uom.convert(qty, product.uom)
