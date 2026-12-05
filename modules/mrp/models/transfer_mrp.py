# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from datetime import date, datetime, time, timedelta


class TransferMrp(Model):
    """Extension of Transfer to add manufacturing procurement."""

    __inherit__ = "Transfer"

    async def _promote_follower(self, follower, outstanding):
        """A manufacturing order's CONSUMING leg keeps the order's demand.

        Everywhere else a follower is told to move what its predecessor moved — that is
        what a receipt's put-away or a delivery's shipment is. The leg that consumes into
        production is different: what it must consume is what the order's bill needs,
        and the staging legs before it may legitimately move less, because part of it was
        already lying free where production takes it from (see
        `ManufacturingOrder._unstaged_demand`). Handed "what arrived", it would drop that
        part from the order. So for this leg — and only this leg, identified by the
        order that names it as its `component_transfer` — the demand stays as planned
        and the leg re-reserves against everything now at its source.
        """
        is_consuming_leg = await get_model("ManufacturingOrder").filter(
            component_transfer=follower.id
        ).exists()
        if is_consuming_leg:
            # Nothing to overwrite: every plan keeps its own planned quantity (a component
            # can appear on several plans, each with its own share), and the leg is still
            # released and re-reserved below exactly as any other follower is.
            outstanding = {}
        return await super()._promote_follower(follower, outstanding)

    async def _dispatch_supply_action(self, step, product, plans, qty_by_plan=None):
        """Handle the 'Manufacture' action; defer everything else upstream."""
        if step.action == "Manufacture":
            return await self._procure_manufacture(product, plans, step, qty_by_plan=qty_by_plan)
        return await super()._dispatch_supply_action(step, product, plans, qty_by_plan=qty_by_plan)

    async def _procure_manufacture(self, product, plans, route_step, qty_by_plan=None):
        """Create Manufacturing Order from demand for 'On Demand' products.

        Receives transfer plans (not lines) so procurement works even when
        there's no stock to reserve.
        """
        ManufacturingOrder = get_model("ManufacturingOrder")
        Bom = get_model("Bom")

        # Use the first plan's variant (plans are grouped by product)
        product_variant = plans[0].product_variant if plans else None

        bom = await Bom.find_production_bom(product=product, product_variant=product_variant)
        if not bom:
            # Names what is being attempted, not what the product is "set to": this also runs
            # for reorder-rule replenishment, and the trigger behind the demand can live on
            # the product, the sale line or the rule.
            raise UserError(
                t(
                    "Product '{product}' has to be manufactured to cover this demand, but it "
                    "has no Bill of Materials. Create one for it first.",
                    product=product.name,
                )
            )

        # Manufacture only the netted shortfall (see Transfer._supply_demand_qty)
        # — the demand free stock did not already cover — never the full plan qty.
        total_qty = 0
        for plan in plans:
            total_qty += await self._supply_demand_qty(plan, qty_by_plan)
        if total_qty <= 0:
            return

        await self.fetch_related("company")

        await product.fetch_related("uom")

        # Extension hook: bridge modules link the MO back to its demand (e.g.
        # sale_mrp sets sale_order so producing the MO reserves the originating
        # sale order's waiting deliveries — mirrors _procure_buy_po_create_vals).
        extra_create_vals = await self._procure_manufacture_mo_create_vals(plans)

        # What the demand asked for, in the ordering party's own words. One MO can cover
        # several demand rows of the same product (two sale lines, two engravings), so
        # every distinct wording is carried — dropping to "the first one" would build the
        # wrong thing for the rest, silently. Order-preserving so it reads like the order.
        wordings = []
        for plan in plans:
            text = (plan.description or "").strip()
            if text and text not in wordings:
                wordings.append(text)

        mo = await ManufacturingOrder.create(
            product_variant=product_variant,
            bom=bom,
            quantity=total_qty,
            uom=product.uom,
            warehouse=self.warehouse,
            description="\n".join(wordings) or None,
            origin=self.origin or self.name,
            company=self.company,
            scheduled_start=await self._manufacture_start_date(product_variant),
            # The demand date is KEPT, not just consumed to derive the start above: it is
            # what this order owes, and the only date on it that does not move with the plan.
            date_deadline=self._demand_deadline(),
            **extra_create_vals,
        )

        # Expand BOM into component lines (programmatic creation, no UI effect)
        await mo.fetch_related("bom")
        await mo._expand_bom_lines()

        # What this order makes belongs to the demand that raised it.
        await get_model("SupplyAssignment").assign_procured(plans, qty_by_plan, supply_manufacturing_order=mo)

        if route_step.auto_confirm:
            await mo.action_confirm()
        return mo

    async def _is_arrival(self):
        """A leg carrying a manufacturing order's output into stock is an arrival too."""
        if await super()._is_arrival():
            return True
        return await get_model("ManufacturingOrder").filter(
            finished_transfer__in=await self._chain_leg_ids() or [self.id]).exists()

    async def _arrival_assignment_q(self):
        """Goods that reached stock from a manufacturing order's output legs were promised
        to whoever that order was assigned to."""
        q = await super()._arrival_assignment_q()
        order_ids = [
            mo.id for mo in await get_model("ManufacturingOrder").filter(
                finished_transfer__in=await self._chain_leg_ids() or [self.id]).with_fields("id").all()
        ]
        if order_ids:
            q = q | Q(supply_manufacturing_order__in=order_ids)
        return q

    async def _manufacture_start_date(self, product_variant):
        """When production has to begin for the goods to exist when they are needed.

        Backward from the demand this order serves: the delivery's own scheduled date,
        less the VARIANT's effective manufacturing lead time (its own override, or the
        product's when blank), less the company's Production Start Buffer. Without this an MO raised for a delivery three weeks out starts today
        and the shop floor has no idea which orders are actually urgent.

        Floored at now, and never pushed past the demand date. Demand that is already
        late cannot be met by scheduling production in the past — the honest answer is
        "start immediately", and the MO then reads as late against its own demand
        rather than hiding the problem in a backdated start.
        """
        Configuration = get_model("Configuration")

        now = utc_now()
        demand = self._demand_deadline() or now

        buffer_days = await Configuration.get_config(
            "manufacturing_start_buffer_days", self.company_id
        )
        # The effective lead time is calculated and NOT stored, so it isn't loaded on a
        # variant that arrived as a plan's relation — reading it raw raises "was not
        # hydrated" and takes the whole confirm down with it. Compute it on the record.
        lead_time = 0
        if product_variant:
            await product_variant.compute_effective_manufacturing_lead_time()
            lead_time = product_variant.effective_manufacturing_lead_time
        offset = lead_time + (buffer_days or 0)
        return max(now, min(demand - timedelta(days=offset), demand))

    def _demand_deadline(self):
        """The date this transfer's demand is owed, as a datetime, or None.

        One normalisation, read by the start-date calculation AND stored on the order, so
        the two can never disagree about which moment the demand named.
        """
        demand = self.scheduled_date
        if not demand:
            return None
        if isinstance(demand, str):
            demand = datetime.fromisoformat(demand)
        if isinstance(demand, date) and not isinstance(demand, datetime):
            demand = datetime.combine(demand, time.min)
        return demand

    async def _procure_manufacture_mo_create_vals(self, plans):
        """Extension hook: extra field values for the MO created by _procure_manufacture.

        Bridge modules override this to link the MO back to its demand. sale_mrp
        sets `sale_order` (resolved from the plans' sale_line) so producing the MO
        can reserve that sale order's waiting deliveries.

        mrp's own case is demand from ANOTHER manufacturing order: this transfer is a
        parent order's component pick, so the MO being raised is a sub-assembly for it.
        Pegging it as a child keeps the parent/child tree (the drill-down, the count, the
        cancel cascade) and lets producing the sub-assembly release the parent's waiting
        components — the manufacture-feeds-manufacture counterpart of sale_mrp's link.
        """
        vals = {}
        ManufacturingOrder = get_model("ManufacturingOrder")
        # The picking chain is linked to its order before the head is confirmed, so this
        # resolves during the very confirm that procures. The head is the leg that pulls
        # from stock and therefore the only one that procures, so matching it is exact.
        parent = await ManufacturingOrder.filter(picking_transfer=self.id).first()
        if parent:
            vals["parent_manufacturing_order"] = parent.id
        return vals
