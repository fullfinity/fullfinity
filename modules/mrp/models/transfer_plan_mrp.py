# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import is_zero


class TransferPlanMrp(Model):
    """Extension of TransferPlan to link component demand to a Manufacturing Order.

    A picking transfer's *plans* are the stable per-component demand — one per BoM
    component, present whether or not stock could be reserved. Reservation lines
    (TransferLine) only exist for the reservable quantity, so binding the MO's
    Components tab to plans (not lines) is what keeps every component visible after
    confirm, each with a live Available/Partial/Waiting status.
    """

    __inherit__ = "TransferPlan"

    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="component_plans",
        description="Manufacturing Order",
        on_delete="CASCADE",
        # Allocation is searched by the manufacturing order a component row serves.
        searchable=True,
        # Not carried onto a DUPLICATE (see TransferPlan.origin_model): the order's
        # Components tab is bound to these plans, so a copy holding the link would add
        # phantom component demand to an order nobody changed.
        clone=False,
    )

    # Which work order consumes this component, when the BoM assigns it to an
    # operation. Empty means it belongs to the order as a whole and is consumed at
    # produce time rather than at a station.
    work_order = ManyToOne(
        "WorkOrder",
        related_name="component_plans",
        description="Work Order",
        on_delete="SET NULL",
        clone=False,
    )

    # Set once a work order has recorded this component's consumption at its station.
    # The Produce wizard leaves such demand alone: its rows are the components still
    # outstanding, and re-writing an already-recorded one would double-count it.
    components_consumed = Boolean(
        default=False,
        description="Consumed at Station",
        # Execution state of the original's demand — a copy has consumed nothing.
        clone=False,
    )

    async def record_consumed(self, transfer, quantity, lot=None, manufacturing_order=None):
        """Write `quantity` (this plan's UoM) as consumed on this component's rows of
        `transfer` — the one answer for the Produce wizard and a work order's station.

        The rows that exist hold the reserved stock, so they are filled first, in order.
        What was consumed beyond them — a component used with nothing held for it, which
        the product's own negative-stock rule then allows or refuses at validation — gets
        a row of its own, on the leg's own locations. Rows exist only for stock held, so
        without this the extra would be recorded nowhere while the demand read consumed.
        """
        TransferLine = get_model("TransferLine")
        remaining = quantity
        for line in await TransferLine.filter(transfer_plan=self.id).order_by("id ASC").all():
            take = min(line.planned_qty, remaining) if remaining > 0 else 0
            await line.update(done_qty=take)
            remaining -= take
        if remaining <= 1e-9:
            return
        await self.fetch_related("product_variant", "uom")
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if product and product.tracking == "Lot" and not lot:
            await self.product_variant.get_display_name()
            raise UserError(
                t(
                    "Pick a lot for {component} — there isn't enough reserved "
                    "stock to cover the consumed quantity.",
                    component=self.product_variant.display_name,
                )
            )
        await transfer.fetch_related("source_location", "dest_location")
        await TransferLine.create(
            transfer=transfer.id,
            transfer_plan=self.id,
            manufacturing_order=manufacturing_order or self.manufacturing_order_id,
            product_variant=self.product_variant.id,
            planned_qty=remaining,
            done_qty=remaining,
            uom=self.uom.id if self.uom else None,
            lot=lot.id if lot else None,
            # The consuming leg's OWN locations: a row on a leg that runs (say)
            # Pre-Production→Production must not claim the order's stock→production pair.
            source_location=transfer.source_location.id if transfer.source_location else None,
            dest_location=transfer.dest_location.id if transfer.dest_location else None,
        )

    async def demand_link_vals(self):
        """Carry the MO onto a plan derived from this one (a component-picking backorder).

        The remaining component demand still belongs to the same order — dropping the
        link would leave it off the MO's Components tab, so the operator would see the
        shortfall vanish rather than move to the follow-up picking.
        """
        vals = await super().demand_link_vals()
        if self.manufacturing_order_id:
            vals["manufacturing_order"] = self.manufacturing_order_id
        if self.work_order_id:
            vals["work_order"] = self.work_order_id
        return vals

    # Live availability of this component's demand, derived from how much of the
    # demand has been exploded into reserved lines. Display-only (store=False) — it
    # tracks the reservation state, which changes as stock arrives / is reserved.
    #
    # "On Order" is a fourth answer, not a shade of the third. A "To Order" component is
    # never served from the shelf — its supply is raised for this order alone — so its
    # demand sits unreserved while a purchase or a child order is outstanding. Reporting
    # that as "Awaiting Stock" contradicted the Available column two inches away, which
    # was truthfully showing a thousand units on hand: what is awaited is this order's
    # own supply, not stock.
    availability = Selection(
        choices=["Available", "Partially Available", "Awaiting Stock", "On Order"],
        description="Availability",
        calculate="compute_plan_availability",
        store=False,
    )

    @Model.calculate("quantity", "reserved_quantity")
    async def compute_plan_availability(self):
        # Both of these once for the whole set, before the loop. The engine hands a compute an
        # entire PAGE of records; `compute_line_totals` already derives its three values for a
        # whole set in one aggregate, and `fetch_related` on a RecordList loads a relation for
        # every row in one query. Per record they were 2N round trips inside a single compute —
        # which is exactly what the batched compute was written to avoid.
        #
        # Wrapped in a RecordList because `self` here is a compute recordset, which resolves an
        # attribute read against a SINGLE record and raises on a set.
        plans = RecordList(list(self))
        if plans:
            await plans.hydrate_calculated_fields(only_fields={"exploded_quantity", "shortfall", "reserved_quantity", "unreserved_quantity", "done_qty"})
            # Everything the dedication test reads, for the whole page: with these in hand
            # `_plan_is_dedicated` (and the sale override that can outrank the product's
            # own setting) answers without a query of its own.
            await plans.fetch_related(
                "uom", "transfer", "product_variant", "product_variant__product", "sale_line"
            )
        # One answer per (transfer, component): the same product appearing twice in a bill
        # asks the same question twice.
        dedicated_by_key = {}
        for record in self:
            rounding = record.uom.rounding if record.uom else None

            demand = record.quantity
            # The name was already right; the figure was not. `exploded_quantity` counts
            # every line, and a line exists for demand with no stock behind it.
            reserved = record.reserved_quantity

            if demand <= 0:
                record.availability = "Available"
            elif reserved + 1e-9 >= demand or is_zero(record.unreserved_quantity, rounding=rounding):
                record.availability = "Available"
            elif is_zero(reserved, rounding=rounding):
                key = (record.transfer_id, record.product_variant_id)
                if key not in dedicated_by_key:
                    dedicated_by_key[key] = bool(
                        record.transfer and await record.transfer._plan_is_dedicated(record)
                    )
                record.availability = "On Order" if dedicated_by_key[key] else "Awaiting Stock"
            else:
                record.availability = "Partially Available"
