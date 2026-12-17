# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class FkRepairLineTax(Model):
    """Junction: a repair line's taxes."""

    _verbose_name = "Repair Line Tax"

    repair_line = ManyToOne(
        "RepairOrderLine",
        related_name="tax_links",
        required=True,
        on_delete="CASCADE",
    )
    tax = ManyToOne(
        "Tax",
        related_name="repair_line_links",
        required=True,
        on_delete="CASCADE",
    )


class FkRepairLineInvoiceLine(Model):
    """Junction: links a repair line to the invoice line(s) that billed it."""

    _verbose_name = "Repair Line Invoice Line Link"

    repair_line = ManyToOne(
        "RepairOrderLine",
        related_name="invoice_line_links",
        required=True,
        on_delete="CASCADE",
    )
    invoice_line = ManyToOne(
        "FinancialDocumentLine",
        related_name="repair_line_links",
        required=True,
        on_delete="CASCADE",
    )


class RepairOrderLine(Model):
    """A line on a repair order.

    Four kinds, driven by ``display_type``:
    - **Part** — a spare product moved through stock. ``operation`` decides direction:
      *Add* consumes it from stock into the repair (installed in the item); *Remove*
      pulls a salvaged part out of the item and puts it back into stock.
    - **Labor** — a service (technician time). No stock movement; billable only.
    - **Section** / **Note** — presentation lines, like sales/invoice documents.
    """

    _verbose_name = "Repair Line"
    _name_field = "description"
    _order_by = ["sequence ASC", "id ASC"]

    repair_order = ManyToOne(
        "RepairOrder",
        related_name="lines",
        required=True,
        description="Repair Order",
        on_delete="CASCADE",
    )
    sequence = Integer(default=10, description="Sequence")

    display_type = Selection(
        choices=["Part", "Labor", "Section", "Note"],
        default="Part",
        description="Type",
        hint="Part: a spare moved through stock.\nLabor: a service charge.\nSection/Note: presentation only.",
    )
    operation = Selection(
        choices=["Add", "Remove"],
        default="Add",
        description="Operation",
        hint="Add installs the part (consumed from stock). Remove salvages the part "
        "back into stock.",
    )

    product_variant = ManyToOne(
        "ProductVariant",
        related_name="repair_order_lines",
        description="Product",
        on_delete="RESTRICT",
        filter="Q(sale_allowed=True)",
    )
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="repair_order_lines_product_uom_cat",
        description="Product UoM Category",
        related_field="product_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    # What picking a product decides — the text, unit, cost, taxes and price — is the LINE's
    # rule, so each is an editable stored compute (see "DERIVED FROM THE PRODUCT" below):
    # derived on every path a line is raised by (the form, an import, the API, an assistant),
    # kept once somebody gives it, derived again when the product changes.
    description = Char(
        max_length=255,
        description="Description",
        calculate="compute_from_product",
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
        related_name="repair_order_lines",
        description="Unit of Measure",
        on_delete="RESTRICT",
        # A unit outside the product's own category cannot convert.
        filter="Q(category=product_uom_category)",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    lot = ManyToOne(
        "Lot",
        related_name="repair_order_lines",
        description="Lot/Serial",
        on_delete="SET NULL",
        hint="Lot or serial of the part, for tracked products.",
        filter="Q(product__variants=product_variant)",
    )

    unit_price = Monetary(
        description="Unit Price",
        currency_field="currency",
        calculate="compute_unit_price",
        store=True,
        readonly=False,
    )
    discount = Float(default=0.0, description="Disc %")
    cost = Monetary(
        description="Unit Cost",
        currency_field="currency",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )

    taxes = ManyToMany(
        "Tax",
        through="FkRepairLineTax",
        related_name="repair_order_lines",
        description="Taxes",
        filter="Q(applies_on__in=['Sale', 'Both'])",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    # An editable compute: derived from the repair (under warranty → not billed; a labor line
    # follows the "Bill Labor by Default" setting) whenever nobody has said otherwise, and
    # derived again when the repair's warranty flag or the line's type changes. A plain
    # `default=True` could not do this — the form posts the default back as an explicit value,
    # so "Under Warranty" changed nothing and the setting was read by nobody.
    billable = Boolean(
        default=True,
        description="Billable",
        hint="Include this line on the customer invoice. Cleared automatically for a "
        "repair under warranty.",
        calculate="compute_billable",
        store=True,
        readonly=False,
    )

    currency = ManyToOne(
        "Currency",
        related_name="repair_order_lines_currency",
        description="Currency",
        related_field="repair_order__currency",
        store=False,
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="repair_order_lines_company",
        description="Company",
        related_field="repair_order__company",
        store=False,
        on_delete="SET NULL",
    )

    subtotal = Monetary(
        description="Subtotal",
        calculate="compute_amounts",
        store=True,
        currency_field="currency",
    )
    price_total = Monetary(
        description="Total",
        calculate="compute_amounts",
        currency_field="currency",
    )

    # === Fulfillment / invoicing tracking ===
    invoice_lines = ManyToMany(
        "FinancialDocumentLine",
        through="FkRepairLineInvoiceLine",
        related_name="repair_lines",
        description="Invoice Lines",
        clone=False,
    )
    qty_invoiced = Float(
        default=0.0,
        description="Invoiced Qty",
        calculate="compute_qty_invoiced",
        store=True,
        precision="uom__rounding",
        suffix_field="uom",
    )
    move_done = Boolean(
        default=False,
        description="Stock Moved",
        clone=False,
        hint="Set once this part's stock movement has been recorded.",
    )
    transfer_move = ManyToOne(
        "TransferMove",
        related_name="repair_order_lines",
        description="Stock Move",
        on_delete="SET NULL",
        clone=False,
    )

    @Model.calculate("quantity", "unit_price", "discount", "taxes", "display_type", "repair_order")
    async def compute_amounts(self):
        """Line subtotal (after discount, ex-tax) and total (incl. tax). Section/Note
        lines carry no amount."""
        for record in self:
            if record.display_type not in ("Part", "Labor"):
                record.subtotal = 0.0
                record.price_total = 0.0
                continue

            await record.fetch_related("repair_order__currency")
            amounts = await get_model("Tax").compute_line(
                record.taxes, record.quantity, record.unit_price, record.discount,
                currency=record.repair_order.currency if record.repair_order else None,
            )
            record.subtotal = amounts["subtotal"]
            record.price_total = amounts["total"]

    @Model.calculate("display_type", "repair_order", "repair_order__under_warranty")
    async def compute_billable(self):
        """Not billed under warranty; a labor line otherwise follows the company's
        "Bill Labor by Default" setting; a part is billed. (A line already invoiced is
        protected by RepairOrder.update refusing a warranty change, not here: reading the
        invoiced quantity would make it a dependency, and its recompute would re-derive —
        and overwrite — a billable flag somebody set by hand.)"""
        await self.fetch_related("repair_order")
        env = env_ctx.get()
        Configuration = get_model("Configuration")
        bill_labor = {}
        for company_id in {
            (r.repair_order.company_id if r.repair_order else None) or env.company_id for r in self
        }:
            bill_labor[company_id] = bool(
                await Configuration.get_config("repair_invoice_labor", company_id)
            )
        for record in self:
            order = record.repair_order
            if order and order.under_warranty:
                record.billable = False
            elif record.display_type == "Labor":
                record.billable = bill_labor[(order.company_id if order else None) or env.company_id]
            else:
                record.billable = True

    @Model.calculate("invoice_lines", "invoice_lines__quantity", "invoice_lines__financial_document__state")
    async def compute_qty_invoiced(self):
        """Sum invoiced quantity from linked invoice lines on posted documents,
        crediting back credit notes."""
        for record in self:
            if not record.id:
                record.qty_invoiced = 0.0
                continue
            total = 0.0
            for inv_line in (record.invoice_lines or []):
                await inv_line.fetch_related("financial_document")
                doc = inv_line.financial_document
                if not doc or doc.state != "Posted":
                    continue
                sign = -1.0 if doc.type in ("Credit Note",) else 1.0
                total += sign * inv_line.quantity
            record.qty_invoiced = total

    async def qty_on_draft_invoices(self) -> float:
        """Quantity of this line already on a DRAFT invoice (credit notes netted) — billed
        but not yet counted in `qty_invoiced`, which follows posted documents only."""
        await self.fetch_related("invoice_lines", "invoice_lines__financial_document")
        total = 0.0
        for inv_line in self.invoice_lines or []:
            doc = inv_line.financial_document
            if not doc or doc.state != "Draft":
                continue
            total += -inv_line.quantity if doc.type == "Credit Note" else inv_line.quantity
        return total

    # =========================================================================
    # DERIVED FROM THE PRODUCT
    # =========================================================================
    # Picking a part or service decides what the line says, its unit, its cost snapshot, its
    # taxes and its price. That used to live in the form's product effect, with a copy of the
    # taxes alone in `create`: a line raised any other way — an import, the API, an assistant
    # — was billed at 0 with no cost. Each value is the caller's once given, and only a change
    # of product (or, for the price, of unit) derives it again. A line with no product — a
    # section, a note, labor typed as free text — keeps whatever it was given.

    @Model.calculate("product_variant", "repair_order")
    async def compute_from_product(self):
        """The description, unit, unit cost and taxes the product gives the line.

        The cost is a snapshot of the product's unit cost in the REPAIR ORDER's currency —
        margin subtracts it from revenue, so a cost left in the product's currency would
        subtract a different unit of account. The taxes are the product's sale taxes under
        the order's tax rule (TaxRule.line_taxes): the line total is computed from them, so a
        line that never derives them charges the customer tax-free and carries that into the
        invoice it raises.
        """
        if not list(self):
            return
        await self.fetch_related(
            "product_variant",
            "product_variant__product",
            "product_variant__product__uom",
            "product_variant__product__sale_taxes",
            # The costing method the cost is read by.
            "product_variant__product__category",
            "repair_order",
            "repair_order__currency",
            "repair_order__tax_rule",
            "taxes",
        )
        TaxRule = get_model("TaxRule")
        for line in self:
            variant = line.product_variant
            product = variant.product if variant else None
            if not product:
                line.description = line.description
                line.uom = line.uom
                line.cost = line.cost
                line.taxes = list(line.taxes or [])
                continue
            order = line.repair_order
            line.description = variant.display_name
            line.uom = product.uom
            line.cost = await variant.get_cost_price_in(
                order.currency if order else None,
                company_id=order.company_id if order else None,
            )
            line.taxes = await TaxRule.line_taxes(
                variant, "Sale", order.tax_rule if order else None
            )

    @Model.calculate("product_variant", "uom", "repair_order")
    async def compute_unit_price(self):
        """The product's sale price per the line's unit, in the repair order's currency —
        FinancialDocumentLine.product_unit_price, the one answer every document line asks,
        so a part is priced here as it is on the invoice it raises.

        Answers to the unit as well as the product: a dozen costs twelve of the base unit.
        """
        if not list(self):
            return
        # Not `uom`'s own relations: it is this page's derived value, worked out by
        # `compute_from_product`, and read as it stands.
        await self.fetch_related(
            "product_variant",
            "product_variant__product",
            "product_variant__product__uom",
            "product_variant__product__currency",
            "product_variant__attribute_values",
            "repair_order",
            "repair_order__currency",
            "repair_order__company",
            "repair_order__company__currency",
        )
        DocumentLine = get_model("FinancialDocumentLine")
        for line in self:
            variant = line.product_variant
            product = variant.product if variant else None
            if not product:
                line.unit_price = line.unit_price
                continue
            order = line.repair_order
            line.unit_price = await DocumentLine.product_unit_price(
                product,
                "Sale",
                variant=variant,
                uom=line.uom,
                currency=order.currency if order else None,
                company=order.company if order else None,
            )

    @Model.ui_effect("product_variant")
    async def on_product_change(self):
        """Clearing the product takes what it derived with it, so the line stops billing the
        old part under its name. (Picking a product derives the line through its computes,
        on every path.)"""
        if self.product_variant:
            return
        self.description = ""
        self.uom = None
        self.unit_price = 0.0
        self.cost = 0.0
        self.taxes = []

    @Model.validate("quantity")
    async def validate_quantity(self):
        if self.display_type in ("Part", "Labor") and (self.quantity) <= 0:
            raise UserError("Quantity must be greater than zero.")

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
                    "UoM '{uom}' is not compatible with the product's unit of measure.",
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
