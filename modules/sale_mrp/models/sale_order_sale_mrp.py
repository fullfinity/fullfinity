# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action


class SaleOrderSaleMrp(Model):
    """Surface related Manufacturing Orders on the Sale Order.

    MOs created via the On-Demand route inherit the SO name into their `origin`
    field (through the Transfer chain in mrp's `_procure_manufacture`). Since
    SaleOrder.name is immutable once assigned, matching on origin is reliable
    and needs no extra FK or backfill.
    """

    __inherit__ = "SaleOrder"

    mo_count = Integer(
        description="Manufacturing Orders Count",
        calculate="compute_mo_count",
        store=False,
    )

    @Model.calculate()
    async def compute_mo_count(self):
        for record in self:
            if not record.name:
                record.mo_count = 0
                continue

            ManufacturingOrder = get_model("ManufacturingOrder")
            # Scoped to this order's company. `origin` is a free-text breadcrumb holding
            # the order number, and once numbering is per company two orders can share
            # one — a user with both ticked would see the other company's orders counted
            # against this one.
            record.mo_count = await ManufacturingOrder.filter(
                origin=record.name, company=record.company_id
            ).count()

    async def action_view_manufacturing_orders(self):
        if not self.name:
            return

        ManufacturingOrder = get_model("ManufacturingOrder")
        mos = await ManufacturingOrder.filter(origin=self.name, company=self.company_id).all()
        mo_ids = [m.id for m in mos]

        if not mo_ids:
            return

        # One order opens AS that order. A stat button whose count reads "1" and then hands
        # back a one-row list makes the reader click twice to reach a record they had
        # already identified — the convention every other stat button on this form follows
        # (Deliveries, Purchases, Invoices).
        if len(mo_ids) == 1:
            return await get_action(model="ManufacturingOrder", record_id=mo_ids[0])

        return await get_action(
            model="ManufacturingOrder",
            global_filter=f"Q(id__in={mo_ids})",
        )


class ManufacturingOrderSaleMrp(Model):
    """Link a make-to-order Manufacturing Order back to the sale order whose
    demand triggered it, and release that order's waiting deliveries once the MO
    is produced — the manufacture counterpart of purchase_inventory's
    receipt-driven delivery reservation.
    """

    __inherit__ = "ManufacturingOrder"

    sale_order = ManyToOne(
        "SaleOrder",
        related_name="manufacturing_orders",
        description="Sale Order",
        on_delete="SET NULL",
        hint="The sale order whose make-to-order demand triggered this MO.",
    )

    async def _backorder_mo_create_vals(self):
        vals = await super()._backorder_mo_create_vals()
        await self.fetch_related("sale_order")
        if self.sale_order:
            vals["sale_order"] = self.sale_order.id
        return vals

    async def _release_mto_demand(self):
        """After production, reserve the originating sale order's pending
        deliveries against the just-produced stock.

        Calls super() first: an MO can be pegged to a parent order as well (a
        sub-assembly under a make-to-order build), and both demands are owed the
        release.
        """
        await super()._release_mto_demand()
        await self.fetch_related("sale_order")
        if self.sale_order:
            await self.sale_order.reserve_pending_deliveries()


class TransferSaleMrp(Model):
    """Link the MO created from an On-Demand manufacture delivery to its sale order."""

    __inherit__ = "Transfer"

    async def _procure_manufacture_mo_create_vals(self, plans):
        vals = await super()._procure_manufacture_mo_create_vals(plans)
        so_id = await self.resolve_sale_order_id_from_plans(plans)
        if so_id:
            vals["sale_order"] = so_id
        return vals
