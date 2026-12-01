# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.utils import build_file_url

# States a work order can be acted on from the floor (i.e. not finished/cancelled).
_OPEN_WO_STATES = ["Pending", "Ready", "In Progress", "Paused"]


class Shopfloor(Model):
    """Backend-for-frontend for the shop-floor operator kiosk.

    Holds no data of its own — every method reads/drives the existing manufacturing
    models (WorkCenter, WorkOrder, ManufacturingOrder, ProduceWizard, ScrapOrder).
    The kiosk is pure UI: these wrappers only delegate to methods that already exist,
    so an uninstalled kiosk leaves manufacturing behaving exactly as before.
    """

    _transient = True
    _verbose_name = "Shop Floor"

    # =========================================================================
    # READ — what the kiosk renders
    # =========================================================================

    @Model.client_callable
    async def ui_work_centers(self):
        """The work centers an operator can pick, each with a live count of its open
        work orders so the chooser shows where work is waiting."""
        WorkCenter = get_model("WorkCenter")
        WorkOrder = get_model("WorkOrder")

        out = []
        for wc in await WorkCenter.filter(active=True).order_by("sequence ASC", "name ASC").all():
            counts = {"Ready": 0, "In Progress": 0, "Paused": 0, "Pending": 0}
            wos = await WorkOrder.filter(work_center=wc.id, state__in=_OPEN_WO_STATES).all()
            for wo in wos:
                counts[wo.state] = counts.get(wo.state, 0) + 1
            out.append(
                {
                    "id": wc.id,
                    "name": wc.name,
                    "code": wc.code or "",
                    "ready": counts["Ready"],
                    "in_progress": counts["In Progress"],
                    "paused": counts["Paused"],
                    "pending": counts["Pending"],
                    "open_total": len(wos),
                }
            )
        return out

    @Model.client_callable
    async def ui_locate(self, work_order_id):
        """Resolve a work order to its work center, so a push deep-link can land the operator
        on the board that holds it. Returns None if the work order (or its center) is gone —
        the kiosk then just stays on the chooser."""
        wo = await get_model("WorkOrder").filter(id=work_order_id).first()
        if not wo:
            return None
        await wo.fetch_related("work_center")
        wc = wo.work_center
        return {"id": wc.id, "name": wc.name} if wc else None

    async def _file_ref(self, value):
        """Resolve a File-field value (attachment id, or a pre-serialized {id, url}) to the
        {name, url, mimetype} shape the kiosk renders. None when there's no document."""
        if not value:
            return None
        attachment_id = value.get("id") if isinstance(value, dict) else value
        if not attachment_id:
            return None
        Attachment = get_model("Attachment")
        att = await Attachment.filter(id=attachment_id).first()
        if not att:
            return None
        # Signed: worksheet documents are private, and the operator reached this one through
        # the kiosk's own access check — possibly via the routing operation's copy, which
        # they need not be able to read directly.
        url = build_file_url(att.id, checksum=att.checksum)
        return {"name": att.name or "Document", "url": url, "mimetype": att.mimetype or ""}

    async def _wo_dict(self, wo):
        """Serialize one work order into the flat shape the kiosk needs."""
        await wo.fetch_related("manufacturing_order", "product", "uom", "bom_operation")
        mo = wo.manufacturing_order
        product = wo.product

        # Work instructions are snapshotted onto the work order when it's created (see
        # ManufacturingOrder._create_work_orders) and are editable per order, so a completed
        # order keeps exactly what the operator saw even if the routing operation is later
        # changed or deleted. Read the order's own copy; fall back to the operation only for
        # orders created before the snapshot existed. The kiosk shows the worksheet and
        # its document behind a "View instructions" button.
        op = wo.bom_operation
        worksheet = (wo.worksheet or (op.worksheet if op else "")) or ""
        doc_value = wo.worksheet_document or (op.worksheet_document if op else None)
        worksheet_document = await self._file_ref(doc_value)

        mo_quantity = mo.quantity if mo else 0
        mo_qty_produced = mo.qty_produced if mo else 0
        tracking = "None"
        if mo:
            await mo.fetch_related("product_variant")
            if mo.product_variant:
                await mo.product_variant.fetch_related("product")
                if mo.product_variant.product:
                    tracking = mo.product_variant.product.tracking or "None"

        return {
            "id": wo.id,
            "name": wo.name,
            "sequence": wo.sequence,
            "state": wo.state,
            "is_working": wo.is_working,
            "quantity": wo.quantity,
            "qty_produced": wo.qty_produced,
            "uom": wo.uom.name if wo.uom else "",
            "expected_duration": wo.expected_duration,
            "actual_duration": wo.actual_duration,
            "worksheet": worksheet,
            "worksheet_document": worksheet_document,
            "has_worksheet": bool(worksheet or worksheet_document),
            "product": product.name if product else "",
            "mo_id": mo.id if mo else None,
            "mo_name": wo.mo_name or "",
            "mo_state": mo.state if mo else "",
            "mo_quantity": mo_quantity,
            "mo_qty_produced": mo_qty_produced,
            "mo_remaining": max(0.0, mo_quantity - mo_qty_produced),
            "product_tracking": tracking,
        }

    @Model.client_callable
    async def ui_work_orders(self, work_center_id):
        """The open work orders at a work center, in run order. Each row carries the
        MO context the kiosk needs to offer 'record production' on completion."""
        WorkOrder = get_model("WorkOrder")
        wos = (
            await WorkOrder.filter(work_center=work_center_id, state__in=_OPEN_WO_STATES)
            .order_by("manufacturing_order ASC", "sequence ASC")
            .all()
        )
        last_wo_by_mo = await self._last_open_wo_by_mo({wo.manufacturing_order_id for wo in wos})

        out = []
        for wo in wos:
            row = await self._wo_dict(wo)
            row["is_last"] = wo.id == last_wo_by_mo.get(wo.manufacturing_order_id)
            out.append(row)
        for wo in await self._finished_routes_awaiting_production(work_center_id):
            row = await self._wo_dict(wo)
            row["is_last"] = True
            out.append(row)
        return out

    async def _finished_routes_awaiting_production(self, work_center_id):
        """Final work orders at this station whose route is finished but whose order has
        not been produced yet.

        Finishing a work order does not produce anything — Produce does. An operator who
        pressed Done on the last station before Produce used to watch the card vanish (only
        open work orders were listed), leaving an order with every station done and nothing
        made, and no way to finish it from the floor. Keeping that last card up, with its
        Produce button, until the order is produced closes the gap."""
        WorkOrder = get_model("WorkOrder")
        done_here = await WorkOrder.filter(
            work_center=work_center_id,
            state="Done",
            manufacturing_order__state__in=["Confirmed", "In Progress"],
        ).all()
        if not done_here:
            return []
        mo_ids = {wo.manufacturing_order_id for wo in done_here if wo.manufacturing_order_id}
        siblings = (
            await WorkOrder.filter(manufacturing_order__in=list(mo_ids))
            .exclude(state="Cancelled")
            .order_by("sequence ASC", "id ASC")
            .all()
        )
        last_by_mo, still_open = {}, set()
        for wo in siblings:
            last_by_mo[wo.manufacturing_order_id] = wo.id   # ascending: the last write wins
            if wo.state in _OPEN_WO_STATES:
                still_open.add(wo.manufacturing_order_id)
        return [
            wo for wo in done_here
            if wo.manufacturing_order_id not in still_open
            and last_by_mo.get(wo.manufacturing_order_id) == wo.id
        ]

    async def _last_open_wo_by_mo(self, mo_ids):
        """MO id -> the id of its last still-open work order, across EVERY work center.

        "Produce" belongs on the order that finishes the *route*, so this has to look at the
        whole MO. Scoping it to the current work center made a mid-route order look final
        whenever it happened to be the only open one at that station — the kiosk then offered
        production on a station the route hadn't reached, while later stations still had work
        to do. Ties on sequence resolve by id so exactly one order carries the button."""
        mo_ids = {mo_id for mo_id in (mo_ids or ()) if mo_id}
        if not mo_ids:
            return {}
        WorkOrder = get_model("WorkOrder")
        siblings = (
            await WorkOrder.filter(manufacturing_order__in=list(mo_ids), state__in=_OPEN_WO_STATES)
            .order_by("sequence ASC", "id ASC")
            .all()
        )
        # Ordered ascending, so the last write per MO wins.
        return {wo.manufacturing_order_id: wo.id for wo in siblings}

    # =========================================================================
    # WRITE — drive the existing work-order state machine
    # =========================================================================

    async def _act(self, work_order_id, method_name):
        WorkOrder = get_model("WorkOrder")
        wo = await WorkOrder.filter(id=work_order_id).first()
        if not wo:
            raise MissingError(t("Work order {work_order_id} not found.", work_order_id=work_order_id))
        method = {
            "action_start": wo.action_start,
            "action_pause": wo.action_pause,
            "action_resume": wo.action_resume,
            "action_done": wo.action_done,
        }[method_name]
        await method()
        fresh = await WorkOrder.filter(id=work_order_id).first()
        return await self._wo_dict(fresh)

    @Model.client_callable
    async def ui_start(self, work_order_id):
        return await self._act(work_order_id, "action_start")

    @Model.client_callable
    async def ui_pause(self, work_order_id):
        return await self._act(work_order_id, "action_pause")

    @Model.client_callable
    async def ui_resume(self, work_order_id):
        return await self._act(work_order_id, "action_resume")

    @Model.client_callable
    async def ui_done(self, work_order_id):
        return await self._act(work_order_id, "action_done")

    # =========================================================================
    # Shared helpers
    # =========================================================================

    async def _mo_for_wo(self, work_order_id):
        WorkOrder = get_model("WorkOrder")
        wo = await WorkOrder.filter(id=work_order_id).first()
        if not wo:
            raise MissingError(t("Work order {work_order_id} not found.", work_order_id=work_order_id))
        await wo.fetch_related("manufacturing_order")
        mo = wo.manufacturing_order
        if not mo:
            raise UserError("This work order is not linked to a manufacturing order.")
        return wo, mo

    async def _stock_options(self, variant_id, location_id):
        """Available lot/serial stock of a variant at a location, for a picker:
        one entry per lot/serial that physically has units on hand there."""
        if not location_id:
            return []
        StockLevel = get_model("StockLevel")
        levels = (
            await StockLevel.filter(product_variant=variant_id, location=location_id, quantity__gt=0)
            .prefetch_related("lot")
            .all()
        )
        out = []
        for lvl in levels:
            if lvl.lot:
                out.append({"lot_id": lvl.lot.id, "name": lvl.lot.name, "on_hand": lvl.quantity})
        out.sort(key=lambda o: o["name"])
        return out

    async def _component_demand(self, mo, work_order=None):
        """The component demand, aggregated by component variant (so duplicate demand
        plans collapse to one row), with the plan ids that back each variant and — for
        tracked components — the lot/serial stock the operator can pick.

        Scoped to `work_order` when given: a component the BoM assigns to an operation
        belongs to that station, so the operator sees their own materials plus anything
        unassigned, not the whole order's bill.
        """
        # Read the CONSUMING leg, not the head of the chain: on a multi-step warehouse
        # the head is a staging move whose lines are already validated, and its
        # components sit in the staging area rather than in stock. ProduceWizard writes
        # consumption onto the same leg, so the kiosk must offer the same plans.
        await mo.fetch_related("picking_transfer", "component_transfer")
        consuming = mo.component_transfer or mo.picking_transfer
        if not consuming:
            return []
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        component_location = await mo.component_location()
        source_id = component_location.id if component_location else None

        plans = (
            await TransferPlan.filter(transfer=consuming.id, components_consumed=False)
            .order_by("id ASC")
            .all()
        )
        if work_order:
            # This station's own components, plus order-wide ones no station owns.
            plans = [p for p in plans if p.work_order_id in (None, work_order.id)]

        by_variant = {}
        for plan in plans:
            await plan.fetch_related("product_variant", "uom")
            variant = plan.product_variant
            if not variant:
                continue
            entry = by_variant.get(variant.id)
            if not entry:
                await variant.fetch_related("product")
                await variant.get_display_name()
                tracking = variant.product.tracking if variant.product else "None"
                entry = by_variant[variant.id] = {
                    "variant_id": variant.id,
                    "name": variant.display_name,
                    "tracking": tracking,
                    "demand": 0.0,
                    "uom": plan.uom.name if plan.uom else "",
                    "plan_ids": [],
                    "reserved": [],
                    "options": [],
                }
            entry["demand"] += plan.quantity
            entry["plan_ids"].append(plan.id)

        # Reserved lots/serials (auto-preselected) and pickable stock, per tracked variant.
        for variant_id, entry in by_variant.items():
            if entry["tracking"] in ("Lot", "Serial"):
                lines = await TransferLine.filter(transfer_plan__in=entry["plan_ids"]).all()
                entry["reserved"] = [ln.lot_id for ln in lines if ln.lot_id]
                entry["options"] = await self._stock_options(variant_id, source_id)
        return list(by_variant.values())

    # =========================================================================
    # RECORD — produced and scrapped quantities on completion
    # =========================================================================

    @Model.client_callable
    async def ui_produce_plan(self, work_order_id):
        """Everything the Produce dialog needs: the finished product (remaining qty +
        its own tracking) and the component demand with lot/serial pickers, so the
        operator can confirm consumption before booking the production."""
        wo, mo = await self._mo_for_wo(work_order_id)
        await mo.fetch_related("product_variant")
        tracking = "None"
        if mo.product_variant:
            await mo.product_variant.fetch_related("product")
            if mo.product_variant.product:
                tracking = mo.product_variant.product.tracking or "None"
        remaining = max(0.0, mo.quantity - mo.qty_produced)
        return {
            "mo_name": mo.name or "",
            "product": mo.product_variant.product.name if mo.product_variant and mo.product_variant.product else "",
            "remaining": remaining,
            "product_tracking": tracking,
            "components": await self._component_demand(mo, work_order=wo),
        }

    @Model.client_callable
    async def ui_produce(self, work_order_id, quantity=None, lot_name=None, serial_prefix=None, components=None):
        """Record finished goods for the work order's MO by running the existing
        produce wizard. `components` is the operator's confirmed consumption (from the
        Produce dialog): per component variant, either a `to_consume` qty (+ optional
        `lot_id`) or a list of `serials` (one lot id per unit for serial-tracked parts).
        We seed the wizard's component grid from that so consumption is explicit — no
        silent backflush of stock the operator didn't confirm."""
        wo, mo = await self._mo_for_wo(work_order_id)

        remaining = mo.quantity - mo.qty_produced
        qty = quantity if quantity is not None else remaining

        # The operator may advance this order (they hold write on it); what producing then
        # does — validate the component transfer, move stock, mint lots, value the output — is
        # the warehouse's and the books', none of which an operator reads. So it runs as the
        # system once that right is checked, as the session close does for a cashier. Run as
        # the operator, Produce refused them at the first component transfer it read.
        await type(mo).validate_access([mo], "update", env_ctx.get())
        ProduceWizard = get_model("ProduceWizard")
        # ProduceWizard is transient (no DB table) — instantiate it in-memory via
        # .new() like the UI does; .create() would attempt a DB insert and fail. The
        # component grid must be seeded through .new() (action_produce re-fetches the
        # relation), so build the rows first and pass them in.
        vals = {"manufacturing_order": mo.id, "quantity": qty}
        if lot_name:
            vals["lot_name"] = lot_name
        if serial_prefix:
            vals["serial_prefix"] = serial_prefix
        with elevate():
            if components:
                vals["component_lines"] = await self._build_consumption_rows(mo, components)
            wizard = await ProduceWizard.new(vals)
            await wizard.action_produce()
        return {"ok": True}

    async def _build_consumption_rows(self, mo, components):
        """Turn the operator's confirmed consumption into ProduceComponentLine grid
        rows keyed by demand plan — serial parts get one qty-1 row per chosen serial,
        lot/untracked parts one row per plan splitting the consumed qty across them.
        Mirrors the shape ProduceWizard._apply_component_consumption expects."""
        TransferPlan = get_model("TransferPlan")
        ProduceComponentLine = get_model("ProduceComponentLine")

        # variant id -> its demand plans (ordered), so we can spread consumption.
        # Same leg as _component_demand — the one that lands in Production.
        await mo.fetch_related("picking_transfer", "component_transfer")
        consuming = mo.component_transfer or mo.picking_transfer
        plans_by_variant = {}
        if consuming:
            for plan in (
                await TransferPlan.filter(transfer=consuming.id, components_consumed=False)
                .order_by("id ASC")
                .all()
            ):
                await plan.fetch_related("product_variant", "uom")
                if plan.product_variant:
                    plans_by_variant.setdefault(plan.product_variant.id, []).append(plan)

        rows = []
        for comp in components:
            variant_id = comp.get("variant_id")
            plans = plans_by_variant.get(variant_id)
            if not plans:
                continue
            uom_id = plans[0].uom.id if plans[0].uom else None

            def _row(plan, to_consume, lot_id):
                return ProduceComponentLine.new(
                    {
                        "transfer_plan": plan.id,
                        "product_variant": variant_id,
                        "demand_qty": plan.quantity,
                        "to_consume": to_consume,
                        "lot": lot_id,
                        "uom": uom_id,
                    },
                    init_mode=False,
                    _skip_defaults=True,
                )

            if comp.get("tracking") == "Serial":
                # One qty-1 row per chosen serial, filling each plan up to its demand.
                serials = list(comp.get("serials") or [])
                si = 0
                for plan in plans:
                    cap = int(round(plan.quantity))
                    for _ in range(cap):
                        if si >= len(serials):
                            break
                        rows.append(await _row(plan, 1, serials[si]))
                        si += 1
            else:
                remaining = comp.get("to_consume")
                if remaining is None:
                    remaining = sum(p.quantity for p in plans)
                lot_id = comp.get("lot_id")
                for plan in plans:
                    take = min(plan.quantity, remaining) if remaining > 0 else 0
                    if take <= 0:
                        continue
                    rows.append(await _row(plan, take, lot_id))
                    remaining -= take
        return rows

    @Model.client_callable
    async def ui_scrap_options(self, work_order_id):
        """The things an operator can scrap for this MO: the finished product (from
        where finished goods land) and each component (from the stock they're picked
        from), each with its lot/serial stock and the location scrap will pull from."""
        wo, mo = await self._mo_for_wo(work_order_id)
        await mo.fetch_related("product_variant", "source_location", "dest_location")

        targets = []
        # Finished product — scrapped from where produced units are stored.
        if mo.product_variant:
            await mo.product_variant.fetch_related("product")
            await mo.product_variant.get_display_name()
            fin_loc = mo.dest_location
            tracking = mo.product_variant.product.tracking if mo.product_variant.product else "None"
            targets.append(
                {
                    "key": "finished",
                    "variant_id": mo.product_variant.id,
                    "name": mo.product_variant.display_name,
                    "kind": "Finished product",
                    "tracking": tracking,
                    "location_id": fin_loc.id if fin_loc else None,
                    "options": await self._stock_options(mo.product_variant.id, fin_loc.id if fin_loc else None)
                    if tracking in ("Lot", "Serial")
                    else [],
                }
            )
        # Components — scrapped from the stock they're consumed out of, which on a
        # multi-step warehouse is the staging area rather than the MO's source.
        component_location = await mo.component_location()
        source_id = component_location.id if component_location else None
        for comp in await self._component_demand(mo):
            targets.append(
                {
                    "key": str(comp["variant_id"]),
                    "variant_id": comp["variant_id"],
                    "name": comp["name"],
                    "kind": "Component",
                    "tracking": comp["tracking"],
                    "location_id": source_id,
                    "options": comp["options"],
                }
            )
        return {"mo_name": mo.name or "", "targets": targets}

    @Model.client_callable
    async def ui_scrap(self, work_order_id, variant_id=None, quantity=1.0, lot_id=None, location_id=None, reason="Damaged"):
        """Scrap a chosen product/component off the floor by validating a ScrapOrder
        against the location it actually lives in (never the production hand-off point,
        which holds no stock). Reuses the engine's scrap path (stock move + cost)."""
        wo, mo = await self._mo_for_wo(work_order_id)

        ProductVariant = get_model("ProductVariant")
        await mo.fetch_related("product_variant", "source_location", "dest_location")

        # Default target: the finished product at its storage location.
        if variant_id is None and mo.product_variant:
            variant_id = mo.product_variant.id
            if location_id is None:
                location_id = mo.dest_location.id if mo.dest_location else None
        if location_id is None:
            location_id = mo.source_location.id if mo.source_location else None

        variant = await ProductVariant.filter(id=variant_id).first()
        if not variant:
            raise UserError("Nothing selected to scrap.")
        await variant.fetch_related("product")
        product = variant.product
        uom = None
        if product:
            await product.fetch_related("uom")
            uom = product.uom
        if product and product.tracking in ("Lot", "Serial") and not lot_id:
            await variant.get_display_name()
            raise UserError(
                t("Pick a lot/serial to scrap for {product}.", product=variant.display_name)
            )

        ScrapOrder = get_model("ScrapOrder")
        scrap = await ScrapOrder.create(
            product_variant=variant_id,
            quantity=quantity,
            uom=uom.id if uom else None,
            lot=lot_id,
            source_location=location_id,
            reason=reason,
            manufacturing_order=mo.id,
        )
        await scrap.action_validate()
        return {"ok": True, "scrap": scrap.name}
