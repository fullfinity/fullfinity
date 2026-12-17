# SPDX-License-Identifier: Apache-2.0
"""Allocation — one place to see and change which waiting order gets which stock.

The rows are the demand itself: a transfer plan is one product wanted by one delivery,
internal transfer or manufacturing order's component pick. Each row says what it already
holds on the shelf (`StockReservation`), what it is promised from goods on their way
(`SupplyAssignment`) and what is still short — stored, so the screen can filter and group on
it. The screen has no logic of its own: Assign and Take From call the same reservation and
assignment code that arrival, the Reserve button and the daily sweep do.
"""
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from fullfinity.engine.utils import round_float

WAITING = ["Waiting", "Ready"]


class TransferPlanAllocation(Model):
    __inherit__ = "TransferPlan"

    # Stored copies of the transfer's own figures, so Allocation can list demand in the order
    # stock goes out (a list sorts by its own columns only). The transfer keeps the answer:
    # Raise/Lower Priority write it there, and these follow.
    priority = Integer(
        related_field="transfer__priority",
        store=True,
        readonly=True,
        description="Priority",
        hint="Higher goes first when there is not enough for everyone. It belongs to the "
        "whole transfer, so it applies to every product on it.",
    )
    needed_by = Datetime(
        related_field="transfer__scheduled_date",
        store=True,
        readonly=True,
        description="Needed By",
    )
    partner = ManyToOne(
        "Contact",
        related_name="allocation_plans",
        related_field="transfer__contact",
        store=False,
        readonly=True,
        on_delete="SET NULL",
        description="Partner",
    )
    # Allocation hands out SHELF stock, and the shelf counts in the product's own unit — so
    # every figure below is in that unit, whatever the order was taken in. Each row used to
    # speak its order line's unit (an order in Dozens read "0.17 Dozens" for 2 units), and the
    # group header added rows in different units together as if they were one.
    stock_uom = ManyToOne(
        "UoM",
        related_name="transfer_plans_stock_unit",
        related_field="product_variant__product__uom",
        store=False,
        on_delete="SET NULL",
        description="Stock Unit",
    )
    allocation_wanted = Float(
        default=0.0,
        precision="stock_uom__rounding",
        calculate="compute_allocation",
        store=True,
        description="Wanted",
        hint="What this order needs, in the unit the product's stock is counted in.",
        suffix_field="stock_uom",
    )
    allocation_held = Float(
        default=0.0,
        precision="stock_uom__rounding",
        calculate="compute_allocation",
        store=True,
        description="Reserved",
        hint="Stock on the shelf held for this order.",
        suffix_field="stock_uom",
    )
    allocation_incoming = Float(
        default=0.0,
        precision="stock_uom__rounding",
        calculate="compute_allocation",
        store=True,
        description="Incoming",
        hint="Promised to this order from a receipt or manufacturing order that has not "
        "arrived yet.",
        suffix_field="stock_uom",
    )
    allocation_short = Float(
        default=0.0,
        precision="stock_uom__rounding",
        calculate="compute_allocation",
        store=True,
        description="Short",
        hint="Wanted but neither held nor promised.",
        suffix_field="stock_uom",
    )
    allocation_status = Selection(
        choices=["Reserved", "Incoming", "Partial", "Short", "Done", "Cancelled"],
        calculate="compute_allocation",
        store=True,
        description="Allocation",
    )

    @Model.calculate(
        "quantity", "uom", "product_variant", "product_variant__product__uom",
        "transfer", "transfer__state",
        "lines", "lines__planned_qty", "lines__reservation", "lines__reservation__state",
        "supply_assignments", "supply_assignments__quantity",
        "supply_assignments__quantity_reserved", "supply_assignments__state",
    )
    async def compute_allocation(self):
        """Held, promised and short for the whole page in three queries."""
        ids = [record.id for record in self if record.id]
        held, incoming, states = {}, {}, {}
        # A STORED figure, recalculated whenever anyone writes a line — a salesperson
        # confirming an order included — so it must not depend on what that person may
        # read: it is derived elevated, and shown only through the grants on this model.
        with elevate():
            await self._allocation_inputs(ids, held, incoming, states)
            to_stock = await self._to_stock_factors()
        for record in self:
            state = states.get(record.transfer_id)
            # The order and its lines speak the order's unit; promises are already kept in
            # the product's. Everything is shown in the product's (see `stock_uom`).
            factor = to_stock.get(record.id, 1.0)
            wanted = record.quantity * factor
            have = held.get(record.id, 0.0) * factor
            promised = incoming.get(record.id, 0.0)
            short = max(0.0, wanted - have - promised)
            record.allocation_wanted = wanted
            record.allocation_held = have
            record.allocation_incoming = promised
            record.allocation_short = short
            if state == "Done":
                record.allocation_status = "Done"
            elif state == "Cancelled":
                record.allocation_status = "Cancelled"
            elif short <= 1e-9:
                record.allocation_status = "Reserved" if promised <= 1e-9 else "Incoming"
            elif have + promised > 1e-9:
                record.allocation_status = "Partial"
            else:
                record.allocation_status = "Short"

    async def _to_stock_factors(self):
        """{plan id: factor} turning a quantity in the plan's unit into the product's — one
        conversion per distinct pair of units on the page (usually one or two), not per row.
        A conversion between two units is a fixed ratio, so a factor is exact."""
        await self.fetch_related("uom", "product_variant", "product_variant__product",
                                 "product_variant__product__uom")
        pairs, units = {}, {}
        for record in self:
            product = record.product_variant.product if record.product_variant else None
            stock = product.uom if product else None
            if record.uom and stock and record.uom.id != stock.id:
                pairs[record.id] = (record.uom.id, stock.id)
                units[(record.uom.id, stock.id)] = (record.uom, stock)
        ratio = {}
        for key, (source, target) in units.items():
            ratio[key] = await source.convert(1.0, target, round_result=False)
        return {plan_id: ratio[key] for plan_id, key in pairs.items()}

    def allocation_demand_q(cls):
        """What counts as demand on stock: the plans of an outbound or internal transfer
        that takes from stock — the first leg of its flow. A multi-step delivery's later
        legs and a receipt's put-away leg move goods already on their way, so they compete
        for nothing. The same condition the Allocation action applies (pinned equal by
        test_allocation.py)."""
        return Q(
            transfer__transfer_type__direction__in=["Outbound", "Internal"],
            transfer__origin_transfer__isnull=True,
        )


    async def _allocation_inputs(self, ids, held, incoming, states):
        """The reads behind compute_allocation, for a page of plans — filled into the three
        dicts the caller passes."""
        if not ids:
            return
        lines = await (
            get_model("TransferLine").filter(transfer_plan__in=ids, reservation__isnotnull=True)
            .skip_calculated_fields().with_fields("transfer_plan", "planned_qty", "reservation").all()
        )
        claim_ids = sorted({line.reservation_id for line in lines})
        live = set()
        if claim_ids:
            live = set(await get_model("StockReservation").filter(
                id__in=claim_ids, state__in=["Reserved", "Partially Consumed"],
            ).values_list("id", flat=True).all())
        for line in lines:
            if line.reservation_id in live:
                held[line.transfer_plan_id] = held.get(line.transfer_plan_id, 0.0) + line.planned_qty
        for row in await get_model("SupplyAssignment").filter(demand__in=ids, state="Assigned").with_fields(
                "demand", "quantity", "quantity_reserved").all():
            incoming[row.demand_id] = incoming.get(row.demand_id, 0.0) + row.outstanding
        transfer_ids = sorted({record.transfer_id for record in self if record.transfer_id})
        if transfer_ids:
            for transfer in await get_model("Transfer").filter(id__in=transfer_ids).with_fields("state").all():
                states[transfer.id] = transfer.state

    # ------------------------------------------------------------------ row actions

    async def action_assign(self):
        """Give this order stock: free stock on hand now, or units still on their way."""
        return {
            "type": "wizard",
            "model": "AllocationAssignWizard",
            "title": t("Assign Stock"),
            "ctx": {"default_demand": self.id},
        }

    async def action_take_from(self):
        """Move units another order holds to this one."""
        return {
            "type": "wizard",
            "model": "AllocationTakeWizard",
            "title": t("Take From Another Order"),
            "ctx": {"default_demand": self.id},
        }

    async def action_clear_assignments(self):
        """Withdraw what was assigned to this order BY HAND from incoming goods. What its own
        procurement raised for it stays — that supply was bought or made for it."""
        SupplyAssignment = get_model("SupplyAssignment")
        rows = await SupplyAssignment.filter(demand=self.id, state="Assigned", basis="Manual").all()
        if rows:
            with elevate():
                await SupplyAssignment.update(rows, state="Cancelled")
        return {
            "type": "notify",
            "color": "green" if rows else "blue",
            "title": t("Assignments"),
            "message": t_plural(
                "Withdrew {count} assignment; arrivals follow the usual order again.",
                "Withdrew {count} assignments; arrivals follow the usual order again.",
                count=len(rows),
            ) if rows else t("Nothing was assigned to this order by hand."),
        }

    async def action_raise_priority(self):
        """Move this order up the queue for every future arrival."""
        return await self._shift_priority(1)

    async def action_lower_priority(self):
        """Move this order down the queue."""
        return await self._shift_priority(-1)

    async def _shift_priority(self, step):
        await self.fetch_related("transfer")
        await self.transfer.update(priority=max(0, self.transfer.priority + step))
        return {"type": "notify", "color": "green", "title": t("Priority"),
                "message": t("{order} now has priority {priority}.", order=self.transfer.name,
                             priority=self.transfer.priority),
                "reload": True}

    async def action_open_transfer(self):
        """The delivery, transfer or pick this demand belongs to."""
        return await get_action(model="Transfer", record_id=self.transfer_id)

    # ------------------------------------------------------------------ shared moves

    async def _release_held(self):
        """Release what this one demand holds, keeping its rows (as Unreserve does for a
        whole transfer). Returns the quantity released, product UoM."""
        StockReservation = get_model("StockReservation")
        TransferLine = get_model("TransferLine")
        claims = await StockReservation.filter(
            origin_model="Transfer", origin_line_model="TransferPlan", origin_line_id=self.id,
            state__in=["Reserved", "Partially Consumed"],
        ).all()
        released = 0.0
        for claim in claims:
            released += claim.quantity - claim.quantity_consumed
            await claim.release()
        for line in await TransferLine.filter(transfer_plan=self.id).all():
            if line.reservation_id or line.lot_id:
                await line.update(reservation=None, lot=None)
        return released

    async def _reserve_up_to(self, quantity):
        """Reserve at most `quantity` (product UoM) for this demand; returns what it got."""
        SupplyAssignment = get_model("SupplyAssignment")
        await self.fetch_related("transfer")
        before = await SupplyAssignment._held_for(self)
        await self.transfer.reserve_available_stock(caps={self.id: quantity})
        return max(0.0, await SupplyAssignment._held_for(self) - before)


class AllocationAssignWizard(Model):
    """Give one waiting order stock: free stock on hand, or units on their way."""

    _transient = True
    _verbose_name = "Assign Stock"

    demand = ManyToOne(
        "TransferPlan", related_name="assign_wizards", required=True, readonly=True,
        on_delete="CASCADE", description="For",
    )
    product_variant = ManyToOne(
        "ProductVariant", related_name="assign_wizards", readonly=True,
        related_field="demand__product_variant", store=False, on_delete="CASCADE",
        description="Product",
    )
    order = ManyToOne(
        "Transfer", related_name="assign_for_wizards", readonly=True,
        related_field="demand__transfer", store=False, on_delete="CASCADE",
        description="For",
    )
    uom = ManyToOne(
        "UoM", related_name="assign_allocation_wizards", readonly=True,
        related_field="demand__product_variant__uom", store=False, on_delete="SET NULL",
        description="Unit of Measure",
    )
    source = Selection(
        choices=["Stock on Hand", "Incoming Transfer"],
        # Wide enough for the sources other modules add ("Manufacturing Order").
        max_length=40,
        default="Stock on Hand",
        required=True,
        description="From",
        hint="Stock on Hand reserves free stock now. An incoming transfer promises units "
        "that have not arrived; they are reserved for this order the moment they do.",
    )
    supply_transfer = ManyToOne(
        "Transfer", related_name="assign_wizards", on_delete="CASCADE",
        description="Incoming Transfer",
        filter="Q(state__in=['Waiting', 'Ready'], transfer_type__direction='Inbound', "
        "plans__product_variant=product_variant)",
    )
    quantity = Float(required=True, precision="uom__rounding", suffix_field="uom", description="Quantity")

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        demand_id = (context or {}).get("default_demand")
        if demand_id:
            plan = await get_model("TransferPlan").filter(id=demand_id).first()
            if plan:
                defaults["quantity"] = plan.allocation_short  # already in the product's unit
        return defaults

    async def _supply(self):
        """The supply keyword this choice of source names (manufacturing adds its own)."""
        if self.source == "Incoming Transfer":
            if not self.supply_transfer_id:
                raise UserError(t("Choose the incoming transfer to assign from."))
            return {"supply_transfer": self.supply_transfer_id}
        return None

    async def action_assign(self):
        await self.fetch_related("demand", "demand__transfer", "demand__product_variant")
        plan = self.demand
        if self.quantity <= 0:
            raise UserError(t("Enter a quantity to assign."))
        if self.source == "Stock on Hand":
            got = await plan._reserve_up_to(self.quantity)
            message = (
                t("Reserved {done} for {order}.", done=round_float(got, digits=3), order=plan.transfer.name)
                if got >= self.quantity - 1e-9 else
                t("Reserved {done} of {wanted} for {order}; that is all the free stock there is.",
                  done=round_float(got, digits=3), wanted=round_float(self.quantity, digits=3), order=plan.transfer.name)
            )
            return {"type": "notify", "color": "green" if got >= self.quantity - 1e-9 else "orange",
                    "title": t("Assign Stock"), "message": message, "close": True, "reload": True}
        await get_model("SupplyAssignment").assign(plan, self.quantity, **await self._supply())
        return {"type": "notify", "color": "green", "title": t("Assign Stock"),
                "message": t("{quantity} will be reserved for {order} when they arrive.",
                             quantity=round_float(self.quantity, digits=3), order=plan.transfer.name),
                "close": True, "reload": True}


class AllocationTakeWizard(Model):
    """Give this order units another order holds — on the shelf first, then promised."""

    _transient = True
    _verbose_name = "Take From Another Order"

    demand = ManyToOne(
        "TransferPlan", related_name="take_wizards", required=True, readonly=True,
        on_delete="CASCADE", description="For",
    )
    product_variant = ManyToOne(
        "ProductVariant", related_name="take_wizards", readonly=True,
        related_field="demand__product_variant", store=False, on_delete="CASCADE",
        description="Product",
    )
    order = ManyToOne(
        "Transfer", related_name="take_for_wizards", readonly=True,
        related_field="demand__transfer", store=False, on_delete="CASCADE",
        description="For",
    )
    uom = ManyToOne(
        "UoM", related_name="take_allocation_wizards", readonly=True,
        related_field="demand__product_variant__uom", store=False, on_delete="SET NULL",
        description="Unit of Measure",
    )
    donor = ManyToOne(
        "Transfer", related_name="donor_wizards", required=True, on_delete="CASCADE",
        description="Take From",
        filter="Q(state__in=['Waiting', 'Ready'], plans__product_variant=product_variant) & "
        "(Q(plans__allocation_held__gt=0) | Q(plans__allocation_incoming__gt=0))",
    )
    quantity = Float(required=True, precision="uom__rounding", suffix_field="uom", description="Quantity")

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        demand_id = (context or {}).get("default_demand")
        if demand_id:
            plan = await get_model("TransferPlan").filter(id=demand_id).first()
            if plan:
                defaults["quantity"] = plan.allocation_short  # already in the product's unit
        return defaults

    async def action_take(self):
        """Read both orders now, never the screen's figures: take what the other order holds
        on the shelf first, then what it is promised, and say how much moved."""
        SupplyAssignment = get_model("SupplyAssignment")
        await self.fetch_related("demand", "demand__transfer", "donor")
        target = self.demand
        if self.donor.id == target.transfer_id:
            raise UserError(t("Choose another order to take from."))
        if self.quantity <= 0:
            raise UserError(t("Enter a quantity to take."))
        donors = await get_model("TransferPlan").filter(
            transfer=self.donor.id, product_variant=target.product_variant_id).prefetch_related("transfer").all()
        if not donors:
            raise UserError(t("{order} does not want this product.", order=self.donor.name))

        wanted, moved = self.quantity, 0.0
        with elevate():
            for donor in donors:
                if wanted - moved <= 1e-9:
                    break
                held = await SupplyAssignment._held_for(donor)
                if held <= 1e-9:
                    continue
                await donor._release_held()
                got = await target._reserve_up_to(min(wanted - moved, held))
                moved += got
                # The other order keeps everything it held except what moved.
                if held - got > 1e-9:
                    await donor._reserve_up_to(held - got)
            await self.donor._check_availability()
            await self.donor.save()
            for donor in donors:
                if wanted - moved <= 1e-9:
                    break
                for row in await SupplyAssignment._in_turn(
                        await SupplyAssignment.filter(demand=donor.id, state="Assigned").all()):
                    take = min(row.outstanding, wanted - moved)
                    if take <= 1e-9:
                        continue
                    remaining = row.quantity - take
                    await row.update(quantity=remaining,
                                     state="Cancelled" if remaining <= row.quantity_reserved + 1e-9 and row.quantity_reserved <= 1e-9 else row.state)
                    await SupplyAssignment.create([{"demand": target.id, "quantity": take,
                                                    "basis": "Manual", **row._supply_keys()}])
                    moved += take
                    if wanted - moved <= 1e-9:
                        break

        complete = moved >= wanted - 1e-9
        message = (
            t("Moved {moved} from {donor} to {order}.", moved=round_float(moved, digits=3),
              donor=self.donor.name, order=target.transfer.name)
            if complete else
            t("Moved {moved} of {wanted} from {donor} to {order}; that is all it had.",
              moved=round_float(moved, digits=3), wanted=round_float(wanted, digits=3), donor=self.donor.name,
              order=target.transfer.name)
        )
        return {"type": "notify", "color": "green" if complete else "orange",
                "title": t("Take From Another Order"), "message": message,
                "close": True, "reload": True}


class TransferAllocation(Model):
    """The door from a transfer: the orders competing for what it brings or wants."""

    __inherit__ = "Transfer"

    allocation_count = Integer(
        calculate="compute_allocation_count",
        store=False,
        description="Allocation",
    )

    async def _allocation_filter(self):
        """A receipt opens the orders waiting on what it brings in; a delivery or pick
        opens everyone competing for the products it wants. (The waiting/done choice is
        the screen's own filter, left to the person.)"""
        variant_ids = sorted({
            vid for vid in await get_model("TransferPlan").filter(transfer=self.id).values_list(
                "product_variant", flat=True).all() if vid
        })
        return f"Q(product_variant__in={variant_ids or [0]})"

    @Model.calculate("plans", "state")
    async def compute_allocation_count(self):
        TransferPlan = get_model("TransferPlan")
        ids = [record.id for record in self if record.id]
        by_transfer = {}
        if ids:
            for plan in await TransferPlan.filter(transfer__in=ids).with_fields("transfer", "product_variant").all():
                by_transfer.setdefault(plan.transfer_id, set()).add(plan.product_variant_id)
        variants = sorted({vid for vids in by_transfer.values() for vid in vids if vid})
        waiting_by_variant = {}
        if variants:
            for plan in await TransferPlan.filter(
                    TransferPlan.allocation_demand_q(), product_variant__in=variants, transfer__state__in=WAITING,
            ).with_fields("product_variant").all():
                waiting_by_variant[plan.product_variant_id] = waiting_by_variant.get(plan.product_variant_id, 0) + 1
        for record in self:
            if record.state in ("Done", "Cancelled", "Draft"):
                record.allocation_count = 0
                continue
            record.allocation_count = sum(waiting_by_variant.get(vid, 0) for vid in by_transfer.get(record.id, ()))

    async def action_view_allocation(self):
        return await get_action(identifier="allocation_action", global_filter=await self._allocation_filter())


class ProductAllocation(Model):
    """The door from a product."""

    __inherit__ = "Product"

    allocation_count = Integer(
        calculate="compute_allocation_count",
        store=False,
        description="Allocation",
    )

    @Model.calculate("variants")
    async def compute_allocation_count(self):
        ids = [record.id for record in self if record.id]
        counts = {}
        if ids:
            TransferPlan = get_model("TransferPlan")
            for plan in await TransferPlan.filter(
                    TransferPlan.allocation_demand_q(), product_variant__product__in=ids, transfer__state__in=WAITING,
            ).with_fields("product_variant").prefetch_related("product_variant").all():
                pid = plan.product_variant.product_id
                counts[pid] = counts.get(pid, 0) + 1
        for record in self:
            record.allocation_count = counts.get(record.id, 0)

    async def action_view_allocation(self):
        return await get_action(identifier="allocation_action",
                                global_filter=f"Q(product_variant__product={self.id})")


class ProductVariantAllocation(Model):
    """The door from one variant: its own waiting orders."""

    __inherit__ = "ProductVariant"

    allocation_count = Integer(
        calculate="compute_allocation_count",
        store=False,
        description="Allocation",
    )

    @Model.calculate("product")
    async def compute_allocation_count(self):
        TransferPlan = get_model("TransferPlan")
        ids = [record.id for record in self if record.id]
        counts = {}
        if ids:
            for plan in await TransferPlan.filter(
                    TransferPlan.allocation_demand_q(), product_variant__in=ids, transfer__state__in=WAITING,
            ).with_fields("product_variant").all():
                counts[plan.product_variant_id] = counts.get(plan.product_variant_id, 0) + 1
        for record in self:
            record.allocation_count = counts.get(record.id, 0)

    async def action_view_allocation(self):
        return await get_action(identifier="allocation_action",
                                global_filter=f"Q(product_variant={self.id})")

