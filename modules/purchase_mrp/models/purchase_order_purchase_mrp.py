# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from datetime import datetime, time
from fullfinity.engine.action_builder import get_action


class PurchaseOrderPurchaseMrp(Model):
    """The manufacturing order a procured purchase order was raised for.

    The link is what this bridge exists to own. Purchasing cannot see manufacturing and
    manufacturing does not raise purchase orders, so neither side can hold a reference to
    the other — exactly as `sale_purchase` owns `PurchaseOrder.sale_order`, and for the
    same reason: the release path has to live where the link does.
    """

    __inherit__ = "PurchaseOrder"

    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="purchase_orders",
        description="Manufacturing Order",
        on_delete="SET NULL",
        hint="The manufacturing order whose components this purchase was raised to supply.",
        # Execution history of one order, not part of the recipe: a duplicated PO is a new
        # order to a vendor, not another claim on the same production run.
        clone=False,
    )

    subcontract_order_count = Integer(
        description="Subcontracted Orders",
        aggregate=Count("subcontract_orders"),
        store=False,
    )

    async def action_view_subcontract_orders(self):
        """Open the production this order gave out."""
        return await get_action(
            identifier="manufacturing_order_action",
            global_filter=f"Q(subcontract_purchase_order__eq={self.id})",
        )

    async def action_confirm(self):
        """Confirming an order for subcontracted work also starts that work.

        A vendor who assembles from parts we supply needs those parts before they can
        build, and the only document that knows the order was placed is this one. So
        confirmation raises the production record and, through it, the transfer that
        ships the components to their site — the same step a buyer would otherwise have
        to remember to do by hand for every order, against a location they have no
        reason to know exists.
        """
        # Raising production records and their component transfers is a cross-domain
        # write a purchasing user has no access to — the same trusted boundary on which
        # this order already creates its receipts.
        with elevate():
            result = await super().action_confirm()
            await self._create_subcontract_orders()
        return result

    async def _create_subcontract_orders(self):
        """One confirmed manufacturing order per line this vendor builds for us.

        There are deliberately TWO doors into subcontracted production and neither
        opens the other. Demand-driven replenishment raises the manufacturing order
        directly (base mrp, which then ships the components to the vendor's site);
        a buyer who wants to place and pay for the work raises this order, and
        confirming it raises the production. Rerouting procurement through here as
        well was tried and removed: it left the work waiting on a draft RFQ nobody
        knew to confirm, and gave two mechanisms one job.
        """
        Bom = get_model("Bom")
        ManufacturingOrder = get_model("ManufacturingOrder")

        await self.fetch_related("lines", "vendor", "company")
        if not self.vendor:
            return

        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            already = await ManufacturingOrder.filter(subcontract_purchase_line=line.id).first()
            if already:
                continue  # already raised; a re-confirm must not double it

            await line.fetch_related("product_variant", "uom")
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product
            if not product:
                continue

            bom = await Bom.find_production_bom(
                product=product, product_variant=line.product_variant
            )
            if not bom or bom.subcontractor_id != self.vendor.id:
                continue

            warehouse = await self._subcontract_warehouse()
            if not warehouse:
                continue

            order = await ManufacturingOrder.create(
                product_variant=line.product_variant,
                bom=bom,
                quantity=line.quantity,
                uom=line.uom,
                warehouse=warehouse,
                subcontractor=self.vendor,
                subcontract_purchase_order=self,
                subcontract_purchase_line=line,
                origin=self.name,
                scheduled_start=utc_now(),
                # What the vendor agreed to: the order's expected date is the date these
                # goods are owed, so the production behind it is owed by then too. The
                # purchase side keeps a DATE; the deadline is a moment, so it lands at
                # the start of that day rather than being coerced to an arbitrary time.
                date_deadline=(
                    datetime.combine(self.expected_date, time.min)
                    if self.expected_date else None
                ),
            )
            await order.action_confirm()

    async def _subcontract_warehouse(self):
        """The warehouse whose stock supplies the components, and whose books the
        finished goods come back to — the receiving warehouse for this order."""
        await self.fetch_related("operation_type", "company")
        if self.operation_type:
            await self.operation_type.fetch_related("warehouse")
            if self.operation_type.warehouse:
                return self.operation_type.warehouse
        # The order's company's main warehouse. Never "the first warehouse in the
        # database": a purchase order always has a company, and any other company's
        # warehouse would be a cross-company reference.
        return await get_model("Warehouse").main_for_company(self.company_id)

    async def action_cancel(self):
        """Cancelling the order cancels the production it started.

        Left running, the component transfer would keep a pick open for goods to ship to
        a vendor who is no longer building anything.
        """
        # Refuse before cancelling the production, not after it is already gone.
        await self._assert_cancellable()
        with elevate():
            await self.fetch_related("subcontract_orders")
            for order in self.subcontract_orders or []:
                if order.state not in ["Done", "Cancelled"]:
                    await order.action_cancel()
            return await super().action_cancel()
