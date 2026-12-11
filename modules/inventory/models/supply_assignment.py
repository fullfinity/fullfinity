# SPDX-License-Identifier: Apache-2.0
"""What incoming supply is FOR.

Two claims, one hand-off. Physical stock held for an order is a `StockReservation` — it
counts against what is on hand, and some ninety places read it as exactly that. Goods still
on their way are a different thing to hold, so they get their own record: a supply
assignment says "this many of what that receipt / purchase / manufacturing order brings in
are for this demand". When the goods land, the assignment becomes a reservation (`hand_out`),
and from then on the reservation tells the rest of the story.

Both a rule and a person write it. Procurement writes one when it raises a purchase or
manufacturing order for a demand (To Order, or the shortfall of an On Demand one); the Allocation screen writes one when someone assigns
incoming goods by hand. Either way arrival reads the same record, so there is one answer to
"what was this supply for" — the release of a made-to-order delivery, the batch it ships and
the cost it carries all follow it.

Which supply: base inventory knows an incoming transfer (`supply_transfer`). Purchase adds the
purchase line (`supply_purchase_line`, which survives a backorder because every receipt of
that line carries it) and manufacturing adds the manufacturing order. Each module that adds a
supply also answers the questions about it, through the hooks on this model and on Transfer.
"""
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from fullfinity.engine.utils import round_float
from fullfinity.engine.savepoint import savepoint

from ._procurement import RESERVATION_ORDER

ASSIGNED, RESERVED, CANCELLED = "Assigned", "Reserved", "Cancelled"


def _ids(supply):
    """Supply keyword arguments as stored ids — callers pass records or ids."""
    return {key: (value.id if isinstance(value, Model) else value) for key, value in supply.items()}


class SupplyAssignment(Model):
    _verbose_name = "Supply Assignment"
    _name_field = "demand_transfer"
    _order_by = ["id ASC"]
    # A system-kept claim: To Order, arrival and the Allocation screen's actions write it,
    # always through the methods below; nobody edits one on a form. The demand's transfer
    # carries the workflow freeze. Nothing locks here.
    _controlled_edits = []

    demand = ManyToOne(
        "TransferPlan",
        related_name="supply_assignments",
        required=True,
        on_delete="CASCADE",
        description="Demand",
    )
    demand_transfer = ManyToOne(
        "Transfer",
        related_name="demand_assignments",
        related_field="demand__transfer",
        on_delete="CASCADE",
        description="For",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="supply_assignments",
        related_field="demand__product_variant",
        on_delete="CASCADE",
        description="Product",
    )
    uom = ManyToOne(
        "UoM",
        related_name="supply_assignments",
        related_field="product_variant__uom",
        store=False,
        on_delete="SET NULL",
        description="Unit of Measure",
    )
    supply_transfer = ManyToOne(
        "Transfer",
        related_name="supply_assignments",
        on_delete="CASCADE",
        description="Incoming Transfer",
    )
    quantity = Float(
        precision=3,
        required=True,
        description="Assigned",
        suffix_field="uom",
    )
    quantity_reserved = Float(
        default=0.0,
        precision=3,
        description="Reserved on Arrival",
        hint="How much of this assignment has arrived and is now held for the order.",
        suffix_field="uom",
    )
    state = Selection(
        choices=[ASSIGNED, RESERVED, CANCELLED],
        default=ASSIGNED,
        description="Status",
    )
    basis = Selection(
        choices=["To Order", "On Demand", "Manual"],
        default="Manual",
        description="Assigned By",
        hint="To Order / On Demand: the supply was raised for this demand. Manual: someone "
        "assigned it on the Allocation screen.",
    )
    supply_reference = Char(
        max_length=255,
        calculate="compute_supply_reference",
        store=False,
        description="From",
    )

    @Model.calculate("supply_transfer")
    async def compute_supply_reference(self):
        for record in self:
            record.supply_reference = await record._supply_label()

    # ------------------------------------------------------------------ supply seams

    async def _supply_label(self):
        """The supply in the words people use for it — purchase and manufacturing name
        their own documents first."""
        await self.fetch_related("supply_transfer")
        return self.supply_transfer.name if self.supply_transfer else ""

    async def _incoming_quantity(self):
        """How much of this product the supply still has to bring in (product UoM)."""
        if not self.supply_transfer_id:
            return 0.0
        return await type(self).incoming_on_transfer(self.supply_transfer_id, self.product_variant_id)

    async def incoming_on_transfer(cls, transfer_id, variant_id):
        TransferPlan = get_model("TransferPlan")
        transfer = await get_model("Transfer").filter(id=transfer_id).first()
        if not transfer or transfer.state in ("Done", "Cancelled"):
            return 0.0
        plans = await TransferPlan.filter(transfer=transfer_id, product_variant=variant_id).all()
        return sum([await plan.get_qty_in_product_uom() for plan in plans])

    async def _received_transfer_ids(self):
        """Transfers that delivered this assignment's goods — where its batches and cost
        layers are found."""
        return [self.supply_transfer_id] if self.supply_transfer_id else []

    def _supply_filter(self):
        """The Q matching every assignment drawing on the same supply as this one."""
        return Q(supply_transfer=self.supply_transfer_id)

    def _supply_keys(self):
        """This assignment's supply as create() values — to promise the same supply to
        another demand."""
        return {"supply_transfer": self.supply_transfer_id} if self.supply_transfer_id else {}

    # ------------------------------------------------------------------ reading

    @property
    def outstanding(self):
        return max(0.0, self.quantity - self.quantity_reserved)

    async def promised_from(cls, supply_q, variant_id):
        """How much of this supply is already assigned and not yet arrived."""
        rows = await cls.filter(supply_q, product_variant=variant_id, state=ASSIGNED).all()
        return sum(row.outstanding for row in rows)

    async def _held_for(cls, plan):
        """Stock held for one demand right now, product UoM."""
        rows = await get_model("StockReservation").filter(
            origin_model="Transfer", origin_line_model="TransferPlan", origin_line_id=plan.id,
            state__in=["Reserved", "Partially Consumed"],
        ).all()
        return sum(r.quantity - r.quantity_consumed for r in rows)

    # ------------------------------------------------------------------ writing

    async def assign(cls, demand, quantity, basis="Manual", **supply):
        """Assign `quantity` (product UoM) of an incoming supply to `demand`.

        Refuses more than the supply still has free: what it brings in, less what is
        already promised to others. The figure is read now, never taken from the screen.
        """
        if quantity <= 0:
            raise UserError(t("Enter a quantity to assign."))
        await demand.fetch_related("transfer", "product_variant")
        if demand.transfer.state not in ("Waiting", "Ready"):
            raise UserError(t("Only a demand that is still waiting can be assigned supply."))
        # An unsaved assignment answers the supply's questions through the same hooks a
        # saved one does, so each supply module answers them once.
        probe = await cls.new({"demand": demand.id, "product_variant": demand.product_variant_id,
                               "quantity": quantity, **_ids(supply)})
        incoming = await probe._incoming_quantity()
        promised = await cls.promised_from(probe._supply_filter(), demand.product_variant_id)
        free = max(0.0, incoming - promised)
        if quantity > free + 1e-9:
            raise UserError(t(
                "{supply} has only {free} of {product} left to assign.",
                supply=await probe._supply_label(), free=round_float(free, digits=3),
                product=demand.product_variant.name,
            ))
        with elevate():
            return (await cls.create([{
                "demand": demand.id, "quantity": quantity, "basis": basis, **_ids(supply),
            }]))[0]

    async def assign_procured(cls, plans, qty_by_plan, **supply):
        """Supply was just raised for these plans' demand: it is theirs.

        Both demand-driven triggers record it. To Order's supply is the only thing that
        demand may ever be served from; On Demand's covers the shortfall stock could not —
        handed to anyone else in turn, the order that raised it would be left short with
        nothing on its way. They differ only in whether free stock may serve the rest.
        """
        from ._procurement import DEMAND_DRIVEN_TRIGGERS

        rows = []
        for plan in plans:
            if not plan.id:
                continue  # a replenishment stub: supply for the shelf, owned by no demand
            await plan.fetch_related("transfer", "product_variant", "product_variant__product")
            transfer = plan.transfer
            product = plan.product_variant.product if plan.product_variant else None
            trigger = await transfer._plan_procurement_trigger(plan, product) if product else None
            if trigger not in DEMAND_DRIVEN_TRIGGERS:
                continue
            qty = await transfer._supply_demand_qty(plan, qty_by_plan)
            if qty and qty > 0:
                # Procurement runs on the leg that carries the order (a multi-step
                # delivery's ship leg); the claim belongs on the leg that takes from stock.
                demand = await transfer._stock_leg_plan(plan)
                rows.append({"demand": demand.id, "quantity": qty, "basis": trigger, **_ids(supply)})
        if rows:
            with elevate():
                await cls.create(rows)

    async def adopt(cls, plans, open_qty, **supply):
        """Upgrade path: supply raised for these demands before assignments existed.

        Each demand-driven plan still waiting, with no assignment of its own, is given its
        unheld quantity from what the supply still has to bring (`open_qty`, product UoM), in
        turn, so the release that used to follow the document links follows the assignment.
        Idempotent: a plan that already has an assignment is left alone. Returns how many
        assignments it wrote."""
        from ._procurement import DEMAND_DRIVEN_TRIGGERS

        if open_qty <= 1e-9 or not plans:
            return 0
        transfer_ids = sorted({plan.transfer_id for plan in plans if plan.transfer_id})
        ordered = await get_model("Transfer").filter(
            id__in=transfer_ids, state__in=["Waiting", "Ready"]).order_by(*RESERVATION_ORDER).all()
        rank = {transfer.id: i for i, transfer in enumerate(ordered)}
        rows = []
        for plan in sorted((p for p in plans if p.transfer_id in rank), key=lambda p: (rank[p.transfer_id], p.id)):
            if open_qty <= 1e-9:
                break
            if await cls.filter(demand=plan.id).exists():
                continue
            await plan.fetch_related("transfer", "product_variant", "product_variant__product")
            product = plan.product_variant.product if plan.product_variant else None
            trigger = await plan.transfer._plan_procurement_trigger(plan, product) if product else None
            if trigger not in DEMAND_DRIVEN_TRIGGERS:
                continue
            need = await plan.get_qty_in_product_uom() - await cls._held_for(plan)
            take = min(need, open_qty)
            if take <= 1e-9:
                continue
            rows.append({"demand": plan.id, "quantity": take, "basis": trigger, **_ids(supply)})
            open_qty -= take
        if rows:
            with elevate():
                await cls.create(rows)
        return len(rows)

    async def cancel_for(cls, supply_q):
        """The supply will not come (cancelled): what was promised from it is void."""
        with elevate():
            rows = await cls.filter(supply_q, state=ASSIGNED).all()
            if rows:
                await cls.update(rows, state=CANCELLED)

    async def carry_to_backorder(cls, field, old_id, new_id, received):
        """A supply arrived in part. Its assignments are served in turn up to what came
        (`received`, {variant id: product-UoM qty}); whatever is beyond it moves to the
        backorder that will bring the rest, split where one assignment straddles the line."""
        with elevate():
            rows = await cls._in_turn(await cls.filter(Q(**{field: old_id}), state=ASSIGNED).all())
        left = dict(received)
        with elevate():
            for row in rows:
                arrived = left.get(row.product_variant_id, 0.0)
                outstanding = row.outstanding
                if arrived >= outstanding - 1e-9:
                    left[row.product_variant_id] = arrived - outstanding
                    continue
                left[row.product_variant_id] = 0.0
                if arrived > 1e-9:
                    # The arrived part stays with this supply; the rest moves.
                    await row.update(quantity=row.quantity_reserved + arrived)
                    await cls.create([{"demand": row.demand_id, "quantity": outstanding - arrived,
                                       "basis": row.basis, field: new_id}])
                else:
                    await row.update(**{field: new_id})

    async def _in_turn(cls, rows):
        """Assignments in the order their demands are served (RESERVATION_ORDER)."""
        transfer_ids = sorted({row.demand_transfer_id for row in rows if row.demand_transfer_id})
        if not transfer_ids:
            return list(rows)
        ordered = await get_model("Transfer").filter(id__in=transfer_ids).order_by(
            *RESERVATION_ORDER).with_fields("id").all()
        rank = {transfer.id: i for i, transfer in enumerate(ordered)}
        return sorted(rows, key=lambda row: (rank.get(row.demand_transfer_id, len(rank)), row.id))

    # ------------------------------------------------------------------ arrival

    async def hand_out(cls, supply_q, arrived):
        """Goods have landed: give them out.

        `arrived` is {variant id: quantity, product UoM} that just became available, and
        `supply_q` matches the assignments on the supply they came from. First every
        assignment on that supply is reserved for its demand, at most what it was promised
        and never more than arrived, in turn. Then — unless automatic reservation is
        switched off — every other demand waiting on those products gets what is left, in
        the same order. The same call for a receipt, a later receiving leg and a finished
        manufacturing order.
        """
        # Bookkeeping of the arrival itself — it reads and reserves for documents of apps the
        # person receiving or producing may have no role in.
        with elevate():
            await cls._hand_out(supply_q, arrived)

    async def _hand_out(cls, supply_q, arrived):
        arrived = {vid: qty for vid, qty in arrived.items() if qty and qty > 0}
        if not arrived:
            return
        left = dict(arrived)
        if supply_q is not None:
            rows = await cls._in_turn(await cls.filter(
                supply_q, state=ASSIGNED, product_variant__in=list(arrived)).all())
            for row in rows:
                cap = min(row.outstanding, left.get(row.product_variant_id, 0.0))
                if cap <= 1e-9:
                    continue
                got = await cls._reserve_for(row.demand_id, cap)
                if got <= 1e-9:
                    continue
                left[row.product_variant_id] = left.get(row.product_variant_id, 0.0) - got
                reserved = row.quantity_reserved + got
                with elevate():
                    await row.update(quantity_reserved=reserved,
                                     state=RESERVED if reserved >= row.quantity - 1e-9 else ASSIGNED)

        if not await get_model("Configuration").get_config("inventory_auto_reserve_cron"):
            return
        await get_model("Transfer").reserve_waiting_for(list(arrived))

    async def _reserve_for(cls, plan_id, quantity):
        """Reserve up to `quantity` for one demand; returns how much it now holds more."""
        plan = await get_model("TransferPlan").filter(id=plan_id).first()
        if not plan:
            return 0.0
        await plan.fetch_related("transfer")
        transfer = plan.transfer
        if transfer.state not in ("Waiting", "Ready"):
            return 0.0
        before = await cls._held_for(plan)
        try:
            async with savepoint():
                await transfer.reserve_available_stock(caps={plan.id: quantity})
        except FullfinityError:
            logger.exception("Could not reserve assigned supply for %s", transfer.name)
            return 0.0
        return max(0.0, await cls._held_for(plan) - before)
