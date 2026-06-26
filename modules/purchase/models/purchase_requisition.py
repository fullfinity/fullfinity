from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class PurchaseRequisition(Model):
    """An internal purchase request that purchasing turns into a purchase order.

    Flow: Draft → Done (a PO is raised from its lines). The *approval step* is NOT
    hand-rolled here — it's delegated to the generic approvals module: configure
    an ApprovalRule on PurchaseRequisition with blocking_actions including
    'action_create_order', and the engine auto-creates the approval request and
    blocks ordering until it's approved. With no rule (or the module absent), the
    requisition simply converts to a PO.
    """

    _verbose_name = "Purchase Requisition"
    _track = True
    _order_by = ["id DESC"]

    name = Char(max_length=100, required=True, description="Reference")
    requester = ManyToOne(
        "User",
        related_name="purchase_requisitions",
        description="Requested By",
        on_delete="SET NULL",
        default=lambda self: self._default_requester(),
    )
    vendor = ManyToOne(
        "Contact",
        related_name="purchase_requisitions",
        description="Preferred Vendor",
        on_delete="SET NULL",
        hint="Vendor to raise the purchase order with once approved.",
    )
    state = Selection(
        choices=["Draft", "Done", "Cancelled"],
        default="Draft",
        description="Status",
    )
    company = ManyToOne(
        "Company",
        related_name="purchase_requisitions",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: self._default_company(),
    )
    notes = Text(description="Justification")
    purchase_order = ManyToOne(
        "PurchaseOrder",
        related_name="requisitions",
        description="Purchase Order",
        on_delete="SET NULL",
    )
    lines = OneToMany(
        "PurchaseRequisitionLine",
        related_name="requisition",
        description="Requested Items",
    )

    def _default_requester(self):
        env = env_ctx.get()
        return env.user.id if (env and env.user) else None

    def _default_company(self):
        env = env_ctx.get()
        return env.active_company_ids[0] if (env and env.active_company_ids) else None

    async def action_cancel(self):
        await self.update(state="Cancelled")

    async def action_reset_to_draft(self):
        await self.update(state="Draft")

    async def action_create_order(self):
        """Raise a purchase order from this requisition's lines.

        This is the action an approval rule should gate (blocking_actions) so it
        only succeeds once the requisition is approved.
        """
        if self.state != "Draft":
            raise UserError("Only a draft requisition can be turned into an order.")
        await self.fetch_related("lines", "vendor", "company")
        if not self.vendor:
            raise UserError("Set a preferred vendor before creating the order.")
        product_lines = [l for l in (self.lines or []) if l.quantity and l.quantity > 0]
        if not product_lines:
            raise UserError("This requisition has no items to order.")

        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        order_vals = {"vendor": self.vendor}
        if self.company:
            order_vals["company"] = self.company
        order = await PurchaseOrder.create(**order_vals)

        for line in product_lines:
            await line.fetch_related("product_variant")
            await PurchaseOrderLine.create(
                order=order,
                display_type="Product",
                description=line.description
                or (line.product_variant.display_name if line.product_variant else self.name),
                product_variant=line.product_variant,
                quantity=line.quantity,
                unit_price=line.estimated_price or 0.0,
            )

        await self.update(state="Done", purchase_order=order)
        return order


class PurchaseRequisitionLine(Model):
    """A requested product + quantity on a purchase requisition."""

    _verbose_name = "Requisition Line"
    _order_by = ["sequence ASC", "id ASC"]

    requisition = ManyToOne(
        "PurchaseRequisition",
        related_name="lines",
        required=True,
        description="Requisition",
        on_delete="CASCADE",
    )
    sequence = Integer(default=10, description="Sequence")
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="purchase_requisition_lines",
        required=True,
        description="Product",
        on_delete="RESTRICT",
    )
    description = Char(max_length=255, description="Description")
    quantity = Float(default=1.0, description="Quantity")
    estimated_price = Monetary(
        default=0.0,
        description="Estimated Price",
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="purchase_requisition_lines",
        description="Currency",
        on_delete="RESTRICT",
        related_field="requisition__company__currency",
        store=False,
    )
