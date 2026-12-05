# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import is_zero
from fullfinity.modules.rental.models._conditions import RETURN_CONDITIONS


class TransferRental(Model):
    """A stock transfer can be the handover of a rental's tracked units.

    Goods tracked by serial or lot number cannot leave the shelf as a bare quantity: the
    warehouse has to say WHICH units go to the customer, and the rental has to get those same
    units back. So pickup and return of tracked goods run through an ordinary internal
    transfer — Stock → On Rent and back — whose lines carry the lot exactly as any other
    transfer's do: reservation suggests the units, the operator changes them on the line, and
    validation moves them. The transfer names the rental it hands over for, and the units a
    rental has out are a signed read of these transfers (see ``RentalOrderLine.units_out``).
    """

    __inherit__ = "Transfer"

    # `SET NULL`, never CASCADE: a rental that is deleted must not take the record of the
    # goods it moved with it. Not cloned — a duplicate is a new transfer, not this handover.
    rental_order = ManyToOne(
        "RentalOrder",
        related_name="stock_transfers",
        description="Rental Order",
        on_delete="SET NULL",
        index=True,
        clone=False,
    )
    rental_event = Selection(
        choices=["Pickup", "Return"],
        description="Rental Handover",
        hint="Whether this transfer sends a rental's units out to the customer or brings them back.",
        clone=False,
    )

    async def _return_is_capped(self):
        """A rental's return is bounded by the units the rental has out
        (`RentalOrderLine.units_out`, checked by the return wizard), not by one pickup: it
        links the latest pickup only to cost the goods coming back, and its units may have
        left on an earlier pickup or a swap."""
        if self.rental_event == "Return":
            return False
        return await super()._return_is_capped()

    async def action_view_rental_order(self):
        """Open the rental this transfer hands over for."""
        return await get_action(model="RentalOrder", record_id=self.rental_order_id)

    async def action_validate(self):
        """A rental's pickup goes out as planned and names units that are free to go; once it
        is done, those units are picked up. (A swap's replacement goes out on a pickup
        transfer too, already recorded on the rental by the swap — ``rental_swap``.)"""
        if not self.rental_order_id or self.rental_event != "Pickup" or self.ctx.get("rental_swap"):
            return await super().action_validate()
        await self.fetch_related("lines")
        if any(line.done_qty > 0 for line in self.lines or []):
            await self._check_rental_pickup()
        result = await super().action_validate()
        if self.state == "Done":
            done = await self._done_by_rental_line()
            # Completing the rental is the consequence of the warehouse validating the
            # handover — whoever validates it need not hold rental rights.
            with elevate():
                order = await get_model("RentalOrder").filter(id=self.rental_order_id).first()
                if order and order.state in ("Confirmed", "Picked Up") and done:
                    await order._complete_pickup(done)
        return result

    async def _done_by_rental_line(self):
        """{rental line id: units this transfer moved}, in the product's unit."""
        await self.fetch_related("lines")
        done = {}
        for line in self.lines or []:
            if line.done_qty <= 0 or not line.rental_line_id:
                continue
            done[line.rental_line_id] = done.get(line.rental_line_id, 0.0) + await line.get_qty_in_product_uom(line.done_qty)
        return done

    async def _check_rental_pickup(self):
        RentalOrderLine = get_model("RentalOrderLine")
        await self.fetch_related(
            "plans", "lines", "lines__product_variant", "lines__product_variant__product", "lines__lot",
            "rental_order",
        )
        done_by_line = {}
        serials = {}
        for line in self.lines or []:
            if line.done_qty <= 0:
                continue
            if not line.rental_line_id:
                raise UserError(
                    t(
                        "{product} is not on {rental}. A rental's pickup sends out only the "
                        "rental's own items.",
                        product=line.product_variant.name,
                        rental=self.rental_order.name,
                    )
                )
            qty = await line.get_qty_in_product_uom(line.done_qty)
            done_by_line[line.rental_line_id] = done_by_line.get(line.rental_line_id, 0.0) + qty
            if line.lot and line.product_variant.product.tracking == "Serial":
                if line.lot.id in serials:
                    raise UserError(
                        t("Serial number {lot} is on this pickup twice.", lot=line.lot.name)
                    )
                serials[line.lot.id] = line.lot

        planned = {}
        for plan in self.plans or []:
            if plan.rental_line_id:
                planned[plan.rental_line_id] = planned.get(plan.rental_line_id, 0.0) + plan.quantity
        with elevate():
            rental_lines = (
                await RentalOrderLine.filter(id__in=list(planned)).prefetch_related("product_variant").all()
                if planned else []
            )
        for rental_line in rental_lines:
            done = done_by_line.get(rental_line.id, 0.0)
            # The pickup asked for is the handover: a part of it left behind would be a unit
            # the rental counts as collected that never went out, or the other way round.
            if not is_zero(done - planned[rental_line.id]):
                raise UserError(
                    t(
                        "{product}: {done} of {quantity} marked done. A pickup goes out as "
                        "asked for — mark every unit done before validating, or pick up fewer.",
                        product=rental_line.product_variant.name,
                        done=f"{done:g}",
                        quantity=f"{planned[rental_line.id]:g}",
                    )
                )

        # A serial is one physical unit: it can be with one customer at a time.
        if serials:
            out = await RentalOrderLine.units_out(lot_ids=list(serials))
            busy = {lot_id: line_id for (line_id, lot_id) in out}
            if busy:
                with elevate():
                    elsewhere = await RentalOrderLine.filter(id__in=list(busy.values())).prefetch_related("order").all()
                by_id = {rl.id: rl for rl in elsewhere}
                lot_id, line_id = next(iter(busy.items()))
                holder = by_id.get(line_id)
                raise UserError(
                    t(
                        "Serial number {lot} is already out on {rental}. Pick a unit that is "
                        "in the warehouse.",
                        lot=serials[lot_id].name,
                        rental=holder.order.name if holder and holder.order else t("another rental"),
                    )
                )


class TransferPlanRental(Model):
    """The rental line a handover's demand is for."""

    __inherit__ = "TransferPlan"

    rental_line = ManyToOne(
        "RentalOrderLine",
        related_name="transfer_plans",
        description="Rental Line",
        on_delete="SET NULL",
        clone=False,
    )

    async def demand_link_vals(self):
        vals = await super().demand_link_vals()
        if self.rental_line_id:
            vals["rental_line"] = self.rental_line_id
        return vals


class TransferLineRental(Model):
    """The rental line a handover's moved units belong to — what ``units_out`` reads."""

    __inherit__ = "TransferLine"

    rental_line = ManyToOne(
        "RentalOrderLine",
        related_name="move_lines",
        description="Rental Line",
        on_delete="SET NULL",
        index=True,
    )
    # On a rental's return, the condition this unit (or lot quantity) came back in — the
    # per-unit record the rental line's own condition summarises.
    rental_condition = Selection(
        choices=RETURN_CONDITIONS,
        description="Return Condition",
        clone=False,
    )

    async def demand_link_vals(self):
        vals = await super().demand_link_vals()
        if self.rental_line_id:
            vals["rental_line"] = self.rental_line_id
        return vals

    async def create(cls, records):
        result = await super().create(records)
        # Lines are exploded from the plan (one per reserved lot or serial), so each takes
        # the plan's rental line unless the caller named one.
        for line in result:
            if line.rental_line_id or not line.transfer_plan_id:
                continue
            await line.fetch_related("transfer_plan")
            if line.transfer_plan and line.transfer_plan.rental_line_id:
                await line.update(rental_line=line.transfer_plan.rental_line_id)
        return result


class ScrapOrderRental(Model):
    """A tracked unit lost on rent is written off by a scrap order that names its rental."""

    __inherit__ = "ScrapOrder"

    _selection_add = {"reason": ["Lost"]}

    rental_line = ManyToOne(
        "RentalOrderLine",
        related_name="scrap_orders",
        description="Rental Line",
        on_delete="SET NULL",
        index=True,
        clone=False,
    )
