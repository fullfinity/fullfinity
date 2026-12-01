# SPDX-License-Identifier: Apache-2.0
from datetime import date

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.fields import field_label
from fullfinity.engine.utils import rounding_to_digits


class ProduceWizard(Model):
    """
    Wizard shown when clicking "Produce" on a Manufacturing Order.

    Collects, in one shopfloor step:
    - Quantity of finished goods to produce (+ lot/serial for the finished product)
    - What was actually consumed per component (qty + lot), via the component grid

    The component grid is pre-filled to backflush (consume the full planned qty with
    the lots already reserved FEFO), so the common case is a single click — but the
    operator can adjust the consumed qty or pick a lot before producing.

    On produce:
    1. Enforces the dedicated-supply rule ("To Order" components) and then the
       material policy (see `mrp_check_material_availability`)
    2. Applies the grid to the picking transfer and validates it (consumes components)
    3. Creates finished goods (Production → Stock)
    """

    _transient = True
    _verbose_name = "Produce"

    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="produce_wizards",
        required=True,
        description="Manufacturing Order",
        on_delete="CASCADE",
    )

    # Actual component consumption — one row per component demand (transfer plan).
    component_lines = OneToMany(
        "ProduceComponentLine",
        related_name="wizard",
        description="Components",
    )

    # Drives the panel's one explanatory alert. A Boolean, with the sentence itself in the
    # view: the operator is told BEFORE Produce refuses, which is the whole difference
    # between a panel that explains itself and one that rejects you after you have decided.
    # Length-stable by construction — the components are named in the grid's Supply column,
    # never in the sentence.
    has_undelivered_supply = Boolean(
        default=False,
        readonly=True,
        description="Awaiting Dedicated Supply",
    )

    # Display info
    product_name = Char(
        max_length=255,
        description="Product",
        readonly=True,
    )
    uom = ManyToOne(
        "UoM",
        related_name="produce_wizards",
        description="Unit of Measure",
        on_delete="SET NULL",
        readonly=True,
    )
    remaining_qty = Float(
        description="Remaining Quantity",
        readonly=True,
        suffix_field="uom",
        precision="uom__rounding",
    )

    # Production details
    quantity = Float(
        default=1.0,
        required=True,
        description="Quantity to Produce",
        suffix_field="uom",
        precision="uom__rounding",
    )
    product_tracking = Selection(
        choices=["None", "Lot", "Serial"],
        description="Tracking",
        readonly=True,
    )

    # Lot-tracked finished product
    lot_name = Char(
        max_length=100,
        description="Lot Number",
    )

    # Serial-tracked finished product
    serial_prefix = Char(
        max_length=100,
        description="Serial Number Prefix",
        # Matches what `action_produce` writes: prefix, a hyphen, a four-digit counter.
        hint="Each unit produced gets this prefix and a running number — for example "
        "DESK-0001, DESK-0002.",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        if not context:
            return defaults

        mo_id = context.get("active_id") or context.get("default_manufacturing_order")
        if not mo_id:
            return defaults

        MO = get_model("ManufacturingOrder")
        mo = await MO.filter(id=mo_id).prefetch_related("product_variant", "lot", "uom").first()
        if not mo:
            return defaults

        await mo.product_variant.fetch_related("product")
        product = mo.product_variant.product

        remaining = mo.quantity - mo.qty_produced

        defaults["manufacturing_order"] = mo_id
        defaults["product_name"] = product.name or ""
        await product.fetch_related("uom")
        # Quantities are expressed in the MO's UoM (which may differ from the
        # product's stocking UoM); label them with the same unit.
        if mo.uom:
            defaults["uom"] = mo.uom
        elif product.uom:
            defaults["uom"] = product.uom
        defaults["remaining_qty"] = remaining
        defaults["quantity"] = remaining
        defaults["product_tracking"] = product.tracking or "None"

        # An order already producing into a lot keeps adding to it. Otherwise the lot
        # number (or serial prefix) is left blank and taken from its sequence when the
        # run is PRODUCED — taking it here used up a number every time the panel was
        # merely opened, so the sequence ran with gaps (see `action_produce`).
        if product.tracking == "Lot" and mo.lot:
            defaults["lot_name"] = mo.lot.name

        rows = await cls._build_component_rows(mo)
        defaults["component_lines"] = rows
        defaults["has_undelivered_supply"] = any(row.supply_state == "On Order" for row in rows)

        return defaults

    @Model.ui_effect("quantity")
    async def on_quantity_change(self):
        """Rescale the components to the run being recorded. The panel opens on the whole
        remaining quantity; lowering it used to leave every row consuming the full
        remaining demand, so a part run used up the parts for units it did not make and
        its backorder then needed them a second time. Lots picked by hand are re-proposed
        from the reservation, since the rows are rebuilt for the new quantity."""
        if not self.manufacturing_order or not self.quantity or self.quantity <= 0:
            return
        await self.fetch_related("manufacturing_order")
        rows = await self._build_component_rows(self.manufacturing_order, produce_qty=self.quantity)
        self.component_lines = rows
        self.has_undelivered_supply = any(row.supply_state == "On Order" for row in rows)

    async def _build_component_rows(cls, mo, produce_qty=None):
        """Grid rows for the component demand (picking-transfer plans).

        `produce_qty` scales the backflush to the run actually being recorded. Left
        empty the rows carry the whole outstanding demand, which is what the form wants
        — it opens on the whole remaining quantity. A caller recording a SHORT run must
        pass it, or the run consumes the parts for units it did not make and the
        backorder then demands them a second time.

        Pre-filled to backflush. Lot/untracked components get one row per plan
        (`to_consume` = full planned demand). **Serial-tracked** components get one
        row *per unit* (each serial is its own qty-1 move), pre-filled with the
        serials already reserved FEFO — leftover units start blank for the operator
        to pick or generate. Rows persist for every component whether or not stock
        could be reserved, so an out-of-stock component is still visible (and, under
        the Defer policy, still consumable).
        """
        # Rows describe the CONSUMING leg — the one landing in Production — so on a
        # multi-step warehouse the grid measures on-hand where the components actually
        # are (Pre-Production), not back in stock where they no longer sit.
        await mo.fetch_related("picking_transfer", "component_transfer")
        consuming = mo.component_transfer or mo.picking_transfer
        if not consuming:
            return []
        component_location = await mo.component_location()

        # What fraction of the outstanding order this run represents.
        outstanding = mo.quantity - mo.qty_produced
        backflush_ratio = 1.0
        if produce_qty is not None and outstanding > 0:
            backflush_ratio = min(1.0, max(0.0, produce_qty / outstanding))

        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")
        ProduceComponentLine = get_model("ProduceComponentLine")

        # Demand already recorded at a work-order station is settled — showing it again
        # here would invite the operator to book the same material twice.
        plans = (
            await TransferPlan.filter(transfer=consuming.id, components_consumed=False)
            .order_by("id ASC")
            .all()
        )
        # Held and already-spent for every component in ONE aggregate — and read off the
        # plan rather than re-derived from the lines below, so the figure the grid shows
        # and the figure `_enforce_dedicated_supply` refuses on can never drift apart.
        if plans:
            await RecordList(plans).hydrate_calculated_fields(
                only_fields={"reserved_quantity", "done_qty"}
            )

        async def _make_row(plan, variant, uom, on_hand, demand, to_consume, lot, supply):
            # Relations are seeded with the RECORD, never its id: a transient row lives only
            # in the payload the wizard opens with, and an id is hydrated into an {id}-only
            # stub that has no name to render — the grid would show the raw record number in
            # its Component and Lot/Serial cells.
            return await get_model("ProduceComponentLine").new(
                {
                    "transfer_plan": plan,
                    "product_variant": variant,
                    "demand_qty": demand,
                    "to_consume": to_consume,
                    "lot": lot,
                    "on_hand_qty": on_hand,
                    "supply_state": supply,
                    "uom": uom,
                },
                init_mode=False,
                _skip_defaults=True,
            )

        rows = []
        for plan in plans:
            await plan.fetch_related("product_variant", "uom")
            variant = plan.product_variant
            if not variant:
                continue
            await variant.fetch_related("product")
            tracking = variant.product.tracking if variant.product else "None"

            lines = await TransferLine.filter(transfer_plan=plan.id).order_by("id ASC").all()
            # The reserved lots, as records — the grid's Lot/Serial cell renders their names.
            lots_by_id = {}
            reserved_lot_ids = [ln.lot_id for ln in lines if ln.lot_id]
            if reserved_lot_ids:
                Lot = get_model("Lot")
                lots_by_id = {lot.id: lot for lot in await Lot.filter(id__in=reserved_lot_ids).all()}

            on_hand = 0
            if component_location:
                on_hand = (
                    await StockLevel.filter(
                        product_variant=variant.id, location=component_location.id
                    ).sum("quantity")
                    or 0
                )

            # Stamped per row, beside the quantity it qualifies, because that is where the
            # operator is looking and it is the only place a per-component fact belongs. A
            # dedicated component's On Hand is the misleading one: a thousand units on the
            # shelf, none of them this order's, so the row says so instead of leaving the
            # number to be read as availability.
            demand = plan.quantity * backflush_ratio
            if await consuming._plan_is_dedicated(plan):
                arrived = max(0, plan.reserved_quantity - plan.done_qty)
                supply = "Available" if arrived + 1e-9 >= demand else "On Order"
            else:
                supply = "Available" if on_hand + 1e-9 >= demand else "Short"

            if tracking == "Serial":
                # One row per unit; seed the reserved serials, leave the rest blank.
                reserved_serials = [lots_by_id[ln.lot_id] for ln in lines if ln.lot_id in lots_by_id]
                units = int(round(demand))
                for i in range(units):
                    seed = reserved_serials[i] if i < len(reserved_serials) else None
                    rows.append(
                        await _make_row(plan, variant, plan.uom, on_hand, 1, 1, seed, supply)
                    )
            else:
                reserved_lots = {ln.lot_id for ln in lines if ln.lot_id}
                seed_lot = lots_by_id.get(next(iter(reserved_lots))) if len(reserved_lots) == 1 else None
                rows.append(
                    await _make_row(
                        plan, variant, plan.uom, on_hand, demand, demand, seed_lot, supply
                    )
                )

        return rows

    # =========================================================================
    # COMPONENT CONSUMPTION
    # =========================================================================

    async def _enforce_dedicated_supply(self, mo):
        """A "To Order" component is consumed from ITS OWN supply, never off the shelf.

        That is the whole meaning of the trigger (see `_procurement.DEDICATED_TRIGGER`):
        the units delivered are the ones raised for this order, and an interchangeable
        unit sitting on the shelf is not an acceptable substitute — which is why the
        transfer leaves such a plan unreserved and procures its full demand instead of
        netting it against stock.

        Reservation honoured that. Consumption did not: `_consume_qty` covers whatever the
        reservations do not with a fresh unreserved line, so producing simply took the
        component off the shelf while the purchase order raised for this very order was
        still outstanding. The order showed "Awaiting Stock" for that component and
        produced anyway.

        Unconditional, unlike the material policy below: dedication is what the product
        IS, not how strict this install wants to be about shortages.
        """
        rows = [row for row in (self.component_lines or []) if (row.to_consume) > 0]
        if not rows:
            return
        consuming = mo.component_transfer or mo.picking_transfer
        if not consuming:
            return

        for row in rows:
            await row.fetch_related("transfer_plan", "product_variant")
        plans = RecordList([row.transfer_plan for row in rows if row.transfer_plan])
        if not plans:
            return
        # Held and already-consumed for every plan in one aggregate, not one pair of
        # round trips per component.
        await plans.hydrate_calculated_fields(only_fields={"reserved_quantity", "done_qty"})
        totals = {plan.id: plan for plan in plans}

        # Names only, and a few of them: the grid behind this toast already shows every
        # component with its required and on-hand figures, and the order's own banner says
        # the supply is coming. A message that restates all of that is unreadable at three
        # components and impossible at thirty.
        undelivered = []
        for row in rows:
            plan = totals.get(row.transfer_plan.id) if row.transfer_plan else None
            if not plan or not await consuming._plan_is_dedicated(plan):
                continue
            # What this run may draw on: the dedicated supply that has arrived and is
            # still unspent. Both figures are in the plan's own unit, which is the unit
            # the grid row was built with.
            arrived = max(0, plan.reserved_quantity - plan.done_qty)
            if (row.to_consume) - arrived > 1e-9:
                await row.product_variant.get_display_name()
                undelivered.append(row.product_variant.display_name)

        if undelivered:
            raise UserError(
                t(
                    "{components} — still on order for {order}. A To Order component is "
                    "never served from stock on hand, so production waits for its own supply.",
                    components=summarize_list(undelivered, limit=3),
                    order=mo.name,
                )
            )

    async def _enforce_material_policy(self, mo):
        """Strict policy (setting on): block producing when any grid row wants to
        consume more of a component than is physically on hand at the source.

        When off, we don't pre-check — inventory enforces its own rule at move time
        (a component consumes below zero only if its product allows negative stock;
        otherwise the transfer validation raises). One source of truth for negative
        stock: the product, not MRP.
        """
        Configuration = get_model("Configuration")
        # `get_config` answers with the field's declared default when nothing is stored,
        # so an untouched install gets Strict without a fallback here.
        strict = await Configuration.get_config("mrp_check_material_availability")
        if not strict:
            return
        # Measure at the location the components are consumed FROM (see
        # `ManufacturingOrder.component_location`) — on a multi-step warehouse that is the staging area,
        # not stock.
        component_location = await mo.component_location()
        if not component_location:
            return

        StockLevel = get_model("StockLevel")
        shortages = []
        for row in self.component_lines or []:
            await row.fetch_related("product_variant", "lot")
            want = row.to_consume
            if want <= 0 or not row.product_variant:
                continue
            filters = {"product_variant": row.product_variant.id, "location": component_location.id}
            if row.lot:
                filters["lot"] = row.lot.id
            on_hand = await StockLevel.filter(**filters).sum("quantity") or 0
            if on_hand < want:
                # The name is enough: the grid this was raised from shows the required and
                # on-hand figures for every row, and a toast cannot hold a table.
                await row.product_variant.get_display_name()
                shortages.append(row.product_variant.display_name)

        if shortages:
            loc = component_location.complete_name or component_location.name
            raise UserError(
                t(
                    "{components} — short at {location}. Replenish, lower the quantity "
                    "consumed, or turn off {setting}.",
                    components=summarize_list(shortages, limit=3),
                    location=loc,
                    setting=field_label(get_model("Configuration"), "mrp_check_material_availability"),
                )
            )

    async def _consumption_value(self, mo, consumption):
        """Await ``consumption`` (the step that moves this run's components into production)
        and return ``(value, layers)``: the value it brought into the production location, in
        company currency (None when nothing valued arrived), and the cost layers it wrote
        there."""
        CostLayer = get_model("CostLayer")
        location = mo.production_location
        if location is None:
            await consumption
            return None, []
        before = await CostLayer.filter(location=location.id).order_by("id DESC").first()
        await consumption
        arrived = CostLayer.filter(location=location.id, id__gt=before.id if before else 0)
        layers = await arrived.filter(quantity__gt=0).all()
        value = float(await arrived.sum("total_cost"))
        return (value if value > 0 else None), layers

    async def _apply_component_consumption(self, mo, picking):
        """Write the grid's consumed qty + lot onto the picking transfer, then validate.

        Grid rows are grouped by their demand plan. A lot/untracked component spreads
        its `to_consume` across the reserved lines and adds one unreserved line for any
        shortfall. A serial component has one row per unit, each consuming a single
        chosen serial as a qty-1 line (each serial is one physical item) — matching a
        reserved serial where possible, else creating a new qty-1 line. An unreserved
        line drives stock negative only where the product's own rule allows it. Then
        validate to consume reservations and record the moves.
        """
        TransferLine = get_model("TransferLine")
        Transfer = get_model("Transfer")

        # Lines are written with this leg's own locations (see _consume_qty).
        await picking.fetch_related("source_location", "dest_location")

        # Reserve any now-available stock first, so on-hand consumption maps to real
        # reservations (and FEFO lots) wherever possible.
        if picking.state == "Waiting":
            # Best-effort top-up, not a demand: a component with nothing on hand is the
            # expected case here (deferred material policy, negative-stock products), so
            # nothing-reserved must not abort the production run.
            await picking.reserve_available_stock()

        # Group rows by demand plan — serial components carry one row per unit.
        rows_by_plan = {}
        for row in self.component_lines or []:
            await row.fetch_related("transfer_plan", "product_variant", "lot", "uom")
            if not row.transfer_plan:
                continue
            rows_by_plan.setdefault(row.transfer_plan.id, []).append(row)

        for plan_id, rows in rows_by_plan.items():
            await rows[0].product_variant.fetch_related("product")
            product = rows[0].product_variant.product
            tracking = product.tracking if product else "None"

            lines = await TransferLine.filter(transfer_plan=plan_id).order_by("id ASC").all()
            # Start from a clean slate — we set done_qty from the grid below.
            for ln in lines:
                if (ln.done_qty) != 0:
                    await ln.update(done_qty=0)

            if tracking == "Serial":
                await self._consume_serial(mo, picking, plan_id, rows, lines)
            else:
                await self._consume_qty(mo, picking, plan_id, rows[0], lines)

        # Setting done_qty (via update/create above) flips the transfer to In
        # Progress, but our local handle is now stale — reload so action_validate
        # sees the live state.
        picking = await Transfer.filter(id=picking.id).prefetch_related("lines").first()
        has_done = any(ln.done_qty > 0 for ln in (picking.lines or []))
        if has_done and picking.state in ["Ready", "In Progress"]:
            # No transfer backorder. Whatever this leg still lists past what was consumed
            # is not owed by it any more: a partial run hands the balance to the order's
            # OWN backorder, which raises its own component supply on confirm, and a
            # component consumed short was simply not used. A backorder here held a second
            # reservation for the same components, Ready, against an order already Done.
            await picking.with_ctx(skip_validate_wizard=True, create_backorder=False).action_validate()
            # A transfer type set to always back-order overrides that decision, so release
            # what it made the same way: cancelling frees the reservations it holds.
            Transfer = get_model("Transfer")
            for leftover in await Transfer.filter(
                backorder_of=picking.id, state__nin=["Done", "Cancelled"]
            ).all():
                await leftover.action_cancel()

    async def _consume_qty(self, mo, picking, plan_id, row, lines):
        """Lot/untracked component: consume `to_consume`, spread across the reserved
        lines (keeping their lots), then add one unreserved line for any shortfall."""
        TransferLine = get_model("TransferLine")
        remaining = row.to_consume
        for ln in lines:
            take = min(ln.planned_qty, remaining) if remaining > 0 else 0
            await ln.update(done_qty=take)
            remaining -= take

        if remaining > 1e-9:
            await row.product_variant.fetch_related("product")
            product = row.product_variant.product
            if product and product.tracking == "Lot" and not row.lot:
                await row.product_variant.get_display_name()
                raise UserError(
                    t(
                        "Pick a lot for {component} — there isn't enough reserved "
                        "stock to cover the consumed quantity.",
                        component=row.product_variant.display_name,
                    )
                )
            await TransferLine.create(
                transfer=picking,
                transfer_plan=plan_id,
                manufacturing_order=mo.id,
                product_variant=row.product_variant.id,
                planned_qty=remaining,
                done_qty=remaining,
                uom=row.uom.id if row.uom else None,
                lot=row.lot.id if row.lot else None,
                # The consuming leg's OWN locations. Using the MO's stock→production
                # pair put a line on a leg that runs (say) Pre-Production→Production,
                # so the line contradicted the transfer carrying it.
                source_location=picking.source_location.id if picking.source_location else None,
                dest_location=picking.dest_location.id if picking.dest_location else None,
            )

    async def _consume_serial(self, mo, picking, plan_id, rows, lines):
        """Serial component: each row is one unit consuming one chosen serial as a
        qty-1 line. Reuse a reserved line for that serial where one exists, else
        create a fresh qty-1 line (unreserved → negative only if the product allows)."""
        TransferLine = get_model("TransferLine")

        # Reserved lines indexed by their serial, so a kept serial reuses its line.
        by_serial = {}
        for ln in lines:
            if ln.lot_id:
                by_serial.setdefault(ln.lot_id, []).append(ln)

        seen_serials = set()
        for row in rows:
            if (row.to_consume) <= 0:
                continue
            if not row.lot:
                await row.product_variant.get_display_name()
                raise UserError(
                    t(
                        "Pick a serial for each unit of {component} you are consuming.",
                        component=row.product_variant.display_name,
                    )
                )
            serial_id = row.lot.id
            if serial_id in seen_serials:
                await row.lot.fetch_related()
                raise UserError(
                    t(
                        "Serial {serial} is selected twice — each serial number is a "
                        "single unit and can only be consumed once.",
                        serial=row.lot.name,
                    )
                )
            seen_serials.add(serial_id)

            matched = by_serial.get(serial_id)
            if matched:
                await matched.pop(0).update(done_qty=1)
            else:
                await TransferLine.create(
                    transfer=picking,
                    transfer_plan=plan_id,
                    manufacturing_order=mo.id,
                    product_variant=row.product_variant.id,
                    planned_qty=1,
                    done_qty=1,
                    uom=row.uom.id if row.uom else None,
                    lot=serial_id,
                    # See _consume_qty: the consuming leg's own locations, not the MO's.
                    source_location=picking.source_location.id if picking.source_location else None,
                    dest_location=picking.dest_location.id if picking.dest_location else None,
                )

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_produce(self):
        """Execute the production."""
        if not self.manufacturing_order:
            raise UserError("No manufacturing order specified.")

        await self.fetch_related("manufacturing_order")
        mo = self.manufacturing_order

        await mo.fetch_related(
            "product_variant",
            "picking_transfer",
            "component_transfer",
            "source_location",
            "production_location",
            "dest_location",
        )
        await mo.product_variant.fetch_related("product")
        product = mo.product_variant.product

        qty = self.quantity
        if qty <= 0:
            raise UserError("Quantity must be greater than zero.")

        remaining = (mo.quantity) - (mo.qty_produced)
        if qty > remaining:
            # Both figures at the ORDER's own unit and precision, with the unit named.
            # Interpolated raw they came out as Python floats — "Cannot produce 10.0. Only
            # 1.0 remaining." — which is the machine's spelling of a quantity, not the
            # operator's, and says nothing about what is being counted.
            await mo.fetch_related("uom")
            digits = rounding_to_digits(mo.uom.rounding if mo.uom else None, default=0)
            unit = f" {mo.uom.name}" if mo.uom else ""
            raise UserError(
                t(
                    "Cannot produce {qty}{unit} — only {remaining}{unit} remaining.",
                    qty=f"{qty:.{digits}f}",
                    remaining=f"{remaining:.{digits}f}",
                    unit=unit,
                )
            )

        # `qty` is entered in the MO's UoM, but stock moves are recorded in the
        # product's stocking UoM. Convert once so the finished-goods moves (and the
        # serial count) land in base units even when the MO produces in another UoM.
        await mo.fetch_related("uom")
        await product.fetch_related("uom")
        prod_qty = qty
        if mo.uom and product.uom and mo.uom.id != product.uom.id:
            prod_qty = await mo.uom.convert(qty, product.uom)

        env = env_ctx.get()
        TransferMove = get_model("TransferMove")
        Lot = get_model("Lot")
        Sequence = get_model("Sequence")

        # 1. Consume components — apply the wizard grid to the picking transfer,
        #    enforce the material policy, then validate to record the moves.
        await self.fetch_related("component_lines")
        if not self.component_lines:
            # Programmatic callers (and the plain backflush path) may open the wizard
            # without the grid seeded — build it from the picking transfer so
            # consumption still happens (defaults to consuming the full planned qty).
            self.component_lines = await self._build_component_rows(mo, produce_qty=qty)
        # Dedication first: it is what the component IS, so it holds whatever the
        # shortage policy below is set to.
        await self._enforce_dedicated_supply(mo)
        await self._enforce_material_policy(mo)
        # Consumption belongs on the leg that lands in Production — the tail of the
        # component chain. On a Direct warehouse that is the picking transfer itself;
        # on a multi-step one the earlier legs are staging moves the warehouse already
        # validated, and writing consumption onto the head recorded it against the
        # wrong locations while leaving the real consuming leg untouched.
        consuming = mo.component_transfer or mo.picking_transfer
        consumed_value, consumed_layers = None, []
        if consuming and consuming.state not in ["Done", "Cancelled"]:
            consumed_value, consumed_layers = await self._consumption_value(
                mo, self._apply_component_consumption(mo, consuming)
            )

        # Steps 2 and 3 are the OUTPUT side, and they run only when producing this
        # order is also what brings the goods in. Work given to an outside assembler
        # that a purchase order was raised for arrives on that order's receipt instead:
        # booking it here as well would invent stock out of nothing, twice over. The
        # consumption above still happens either way — the components really were used.
        if await mo.delivers_own_finished_goods():
            # 2. Produce finished goods.
            #    Goods come off the floor into the finished-goods route's FIRST destination
            #    — stock on a Direct warehouse, Post-Production on a two-step one — and
            #    `_route_finished_goods` below carries them the rest of the way. Recording
            #    them straight into mo.dest_location, as this once did, skipped the storing
            #    leg entirely and made the two-step preset a no-op on the output side.
            finished_destination = await mo.finished_goods_destination()
            finished_lines_data = []
            last_layer = await get_model("CostLayer").filter().order_by("id DESC").first()
            output_after_id = last_layer.id if last_layer else 0

            # How the run's cost is split between what came off the line. A by-product
            # that carries none of it is valued at nothing and makes the main product
            # look more expensive than it is; both halves of that were wrong while
            # nothing read a share.
            await mo.fetch_related("bom", "currency")
            cost_shares = await mo.bom.byproduct_cost_shares()
            run_cost = 0.0
            if len(cost_shares) > 1:
                run_cost = await mo.bom.build_cost(
                    qty, currency=mo.currency, company_id=mo.company_id
                )
            # A Standard-costed output is valued at its standard whatever the run cost (no
            # unit cost on the move resolves to it); what the run cost beyond that is the
            # production variance, settled at 3c.
            CostLayer = get_model("CostLayer")
            with as_company(mo.company_id):
                main_actual = await CostLayer.carries_actual_cost(mo.product_variant)
            main_unit_cost = None
            if run_cost and prod_qty and main_actual:
                main_unit_cost = run_cost * cost_shares[None] / prod_qty
            elif consumed_value and prod_qty and main_actual:
                # No by-product to share it with: what comes off the line is worth what went
                # into it. Without this the output was valued at the product's master cost
                # (nothing, for a product that is only ever made), and the components' value
                # stayed behind in the production location for good — cost of sales too low,
                # a work-in-progress balance that only ever grew.
                main_unit_cost = consumed_value / prod_qty

            # Unlike a receipt, manufacturing knows exactly when the goods were made — so the
            # finished lot's shelf life is counted from today rather than being guessed.
            # `Lot.create` turns this into the expiry, removal and alert dates.
            produced_on = date.today()

            if product.tracking == "Serial":
                int_qty = int(prod_qty)
                if int_qty != prod_qty:
                    raise UserError("Serial-tracked products must be produced in whole quantities.")

                prefix = self.serial_prefix or await Sequence.get_next("serial_number_sequence")
                for i in range(int_qty):
                    sn = f"{prefix}-{str(i + 1).zfill(4)}"
                    serial = await Lot.create(
                        name=sn,
                        product=product,
                        lot_type="Serial",
                        manufacturing_date=produced_on,
                    )
                    await TransferMove.record(
                        product_variant=mo.product_variant,
                        quantity=1,
                        source_location=mo.production_location,
                        dest_location=finished_destination,
                        move_type="Internal",
                        lot=serial,
                        origin=mo.name,
                        unit_cost=main_unit_cost,
                    )
                    finished_lines_data.append(
                        {
                            "product_variant": mo.product_variant,
                            "planned_qty": 1,
                            "uom": product.uom,
                            "lot": serial,
                        }
                    )

            elif product.tracking == "Lot":
                lot_name = self.lot_name or await Sequence.get_next("lot_number_sequence")
                lot = await Lot.filter(name=lot_name, product=product).first()
                if not lot:
                    lot = await Lot.create(
                        name=lot_name,
                        product=product,
                        lot_type="Lot",
                        manufacturing_date=produced_on,
                    )
                await mo.update(lot=lot)
                await TransferMove.record(
                    product_variant=mo.product_variant,
                    quantity=prod_qty,
                    source_location=mo.production_location,
                    dest_location=finished_destination,
                    move_type="Internal",
                    lot=lot,
                    origin=mo.name,
                    unit_cost=main_unit_cost,
                )
                finished_lines_data.append(
                    {
                        "product_variant": mo.product_variant,
                        "planned_qty": prod_qty,
                        "uom": product.uom,
                        "lot": lot,
                    }
                )
            else:
                await TransferMove.record(
                    product_variant=mo.product_variant,
                    quantity=prod_qty,
                    source_location=mo.production_location,
                    dest_location=finished_destination,
                    move_type="Internal",
                    origin=mo.name,
                    unit_cost=main_unit_cost,
                )
                finished_lines_data.append(
                    {
                        "product_variant": mo.product_variant,
                        "planned_qty": prod_qty,
                        "uom": product.uom,
                    }
                )

            # 3. Produce by-products — scale by the produced fraction of one BoM batch,
            #    measuring the produced quantity in the BoM's UoM.
            await mo.fetch_related("bom")
            await mo.bom.fetch_related("lines", "uom")
            bom_qty = mo.bom.quantity or 1.0
            produced_in_bom_uom = qty
            if mo.uom and mo.bom.uom and mo.uom.id != mo.bom.uom.id:
                produced_in_bom_uom = await mo.uom.convert(qty, mo.bom.uom)
            bp_ratio = produced_in_bom_uom / bom_qty
            for bom_line in mo.bom.lines or []:
                if not bom_line.is_byproduct:
                    continue
                await bom_line.fetch_related("component_variant", "uom")
                bp_qty = bom_line.quantity * bp_ratio
                if bp_qty <= 0:
                    continue
                byproduct_unit_cost = None
                share = cost_shares.get(bom_line.id)
                if run_cost and share and bp_qty:
                    with as_company(mo.company_id):
                        if await CostLayer.carries_actual_cost(bom_line.component_variant):
                            byproduct_unit_cost = run_cost * share / bp_qty

                await TransferMove.record(
                    product_variant=bom_line.component_variant,
                    quantity=bp_qty,
                    source_location=mo.production_location,
                    dest_location=finished_destination,
                    move_type="Internal",
                    origin=mo.name,
                    unit_cost=byproduct_unit_cost,
                )
                # By-products come off the same floor and follow the same storing route.
                finished_lines_data.append(
                    {
                        "product_variant": bom_line.component_variant,
                        "planned_qty": bp_qty,
                        "uom": bom_line.uom,
                    }
                )

            # 3b. Carry everything produced along the rest of the finished-goods route.
            #     No-op on a Direct warehouse, where step 2 already landed goods in stock.
            await mo._route_finished_goods(finished_lines_data)

            # 3c. Close the run at the production location: the components it consumed are
            #     used up and the goods it made were received there, so production is left
            #     holding nothing of this run. What the run cost beyond the value of its
            #     output is decided there: folded into an actual-cost product, or booked as
            #     the production variance of a standard-cost one
            #     (`CostLayer.settle_production_run`).
            await CostLayer.settle_production_run(
                mo.production_location, consumed_layers, output_after_id, mo.product_variant,
                reference=mo.name,
            )

        # 4. Handle partial production (backorder) or completion
        new_qty_produced = (mo.qty_produced) + qty
        is_complete = new_qty_produced >= (mo.quantity)

        if not is_complete:
            await mo._create_backorder(new_qty_produced)

        # 5. Complete work orders
        await mo.fetch_related("work_orders")
        for wo in mo.work_orders or []:
            if wo.state not in ["Done", "Cancelled"]:
                await wo.action_done()

        from datetime import datetime

        await mo.update(
            qty_produced=new_qty_produced,
            state="Done",
            actual_end=utc_now(),
        )

        # Finished goods are now in stock — release the make-to-order demand that was
        # waiting on this production: a parent order whose components these are, and
        # (via sale_mrp) a sale order whose delivery could not reserve them.
        await mo._release_mto_demand()

        return {"type": "close", "reload": True}


class ProduceComponentLine(Model):
    """One consumed-component row in the Produce wizard grid.

    Transient (in-memory) — mirrors a picking-transfer demand plan. `to_consume`
    pre-fills to the full planned demand (backflush); the operator can edit it and
    pick a lot before producing.
    """

    _transient = True
    _verbose_name = "Component to Consume"

    wizard = ManyToOne(
        "ProduceWizard",
        related_name="component_lines",
        required=True,
        on_delete="CASCADE",
        description="Produce Wizard",
    )
    transfer_plan = ManyToOne(
        "TransferPlan",
        related_name="produce_component_lines",
        on_delete="CASCADE",
        description="Demand",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="produce_component_lines",
        required=True,
        on_delete="CASCADE",
        description="Component",
    )
    product = ManyToOne(
        "Product",
        related_name="produce_component_lines",
        related_field="product_variant__product",
        store=False,
        on_delete="CASCADE",
        description="Product Template",
    )
    tracking = Selection(
        choices=["None", "Lot", "Serial"],
        related_field="product_variant__product__tracking",
        store=False,
        description="Tracking",
    )
    uom = ManyToOne(
        "UoM",
        related_name="produce_component_lines",
        on_delete="SET NULL",
        description="Unit",
    )
    demand_qty = Float(
        default=0.0,
        readonly=True,
        description="Required",
        suffix_field="uom",
        precision="uom__rounding",
    )
    to_consume = Float(
        default=0.0,
        description="To Consume",
        suffix_field="uom",
        # The same precision as Required and On Hand beside it — without it the grid read
        # "8 Units | 978 Units | 8.00 Units" for one component.
        precision="uom__rounding",
        hint="How much of this component was actually used. Defaults to the planned "
        "quantity (backflush).",
    )
    lot = ManyToOne(
        "Lot",
        related_name="produce_component_lines",
        on_delete="SET NULL",
        description="Lot/Serial",
        hint="Required for lot/serial-tracked components when consuming stock that "
        "wasn't reserved.",
    )
    # Whether this component's supply is actually THIS order's to consume — the question
    # `on_hand_qty` beside it cannot answer. Stamped when the grid is built, like the
    # on-hand figure, rather than computed per row: both are a snapshot of the moment the
    # panel opened, and a transient row is never re-queried.
    supply_state = Selection(
        choices=["Available", "On Order", "Short"],
        readonly=True,
        description="Supply",
        hint="On Order: supplied To Order, and its own supply has not arrived — stock on "
        "the shelf belongs to other demand. Short: not enough on hand to consume.",
    )
    on_hand_qty = Float(
        default=0.0,
        readonly=True,
        description="On Hand",
        suffix_field="uom",
        precision="uom__rounding",
    )
