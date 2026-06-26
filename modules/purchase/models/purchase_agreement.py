from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import date


class PurchaseAgreement(Model):
    """A blanket/framework purchase agreement with a vendor.

    Holds agreed products, quantities and prices over a validity period; purchase
    orders are generated against it (pulling the agreed unit prices), so repeat
    buying from the same vendor doesn't re-negotiate every time.
    """

    _verbose_name = "Purchase Agreement"
    _track = True
    _order_by = ["date_start DESC", "id DESC"]

    name = Char(max_length=100, required=True, description="Reference")
    vendor = ManyToOne(
        "Contact",
        related_name="purchase_agreements",
        required=True,
        description="Vendor",
        on_delete="RESTRICT",
    )
    state = Selection(
        choices=["Draft", "Confirmed", "Closed"],
        default="Draft",
        description="Status",
    )
    date_start = Date(description="Valid From", default=lambda self: date.today())
    date_end = Date(description="Valid To")
    company = ManyToOne(
        "Company",
        related_name="purchase_agreements",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: self._default_company(),
    )
    currency = ManyToOne(
        "Currency",
        related_name="purchase_agreements",
        description="Currency",
        on_delete="RESTRICT",
    )
    lines = OneToMany(
        "PurchaseAgreementLine",
        related_name="agreement",
        description="Agreed Items",
    )
    notes = Text(description="Terms")

    order_count = Integer(
        default=0,
        description="Orders",
        calculate="compute_order_count",
        store=False,
    )

    def _default_company(self):
        env = env_ctx.get()
        return env.active_company_ids[0] if (env and env.active_company_ids) else None

    @Model.calculate()
    async def compute_order_count(self):
        PurchaseOrder = get_model("PurchaseOrder")
        for record in self:
            record.order_count = await PurchaseOrder.filter(agreement=record.id).count() if record.id else 0

    async def action_confirm(self):
        if self.state != "Draft":
            raise UserError("Only draft agreements can be confirmed.")
        await self.update(state="Confirmed")

    async def action_close(self):
        await self.update(state="Closed")

    async def action_reset_to_draft(self):
        await self.update(state="Draft")

    async def action_create_order(self):
        """Generate a purchase order from this agreement's agreed items + prices."""
        if self.state != "Confirmed":
            raise UserError("Confirm the agreement before creating orders from it.")

        await self.fetch_related("lines", "vendor", "company", "currency")
        product_lines = [l for l in (self.lines or []) if l.quantity and l.quantity > 0]
        if not product_lines:
            raise UserError("Add at least one item with a quantity before creating an order.")

        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        order_vals = {"vendor": self.vendor, "agreement": self}
        if self.company:
            order_vals["company"] = self.company
        if self.currency:
            order_vals["currency"] = self.currency
        order = await PurchaseOrder.create(**order_vals)

        for line in product_lines:
            await line.fetch_related("product_variant")
            await PurchaseOrderLine.create(
                order=order,
                display_type="Product",
                description=line.product_variant.display_name if line.product_variant else (self.name or ""),
                product_variant=line.product_variant,
                quantity=line.quantity,
                unit_price=line.unit_price or 0.0,
            )

        return order


class PurchaseAgreementLine(Model):
    """An agreed product + quantity + price on a purchase agreement."""

    _verbose_name = "Agreement Line"
    _order_by = ["sequence ASC", "id ASC"]

    agreement = ManyToOne(
        "PurchaseAgreement",
        related_name="lines",
        required=True,
        description="Agreement",
        on_delete="CASCADE",
    )
    sequence = Integer(default=10, description="Sequence")
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="purchase_agreement_lines",
        required=True,
        description="Product",
        on_delete="RESTRICT",
    )
    quantity = Float(default=1.0, description="Agreed Quantity")
    unit_price = Monetary(
        default=0.0,
        description="Agreed Price",
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="purchase_agreement_lines",
        description="Currency",
        on_delete="RESTRICT",
        related_field="agreement__currency",
        store=False,
    )
