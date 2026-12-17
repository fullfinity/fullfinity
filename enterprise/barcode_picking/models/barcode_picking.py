# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

# Transfers an operator can act on from the scanner (not draft, not finished).
_SCANNABLE_STATES = ["Ready", "In Progress"]


class BarcodePicking(Model):
    """Backend-for-frontend for the fullscreen barcode scanner app.

    Holds no data of its own. It wraps the base engine's identity resolution
    (`BarcodeRuleSet.resolve_scan`) and drives the EXISTING transfer machinery — it
    only ever updates a `TransferLine`'s `done_qty`/`lot` and calls
    `Transfer.action_validate`. Moves, reservations, cost layers and traceability are
    still produced by validation, so a scan books exactly what a manual edit would.

    The `scan` method is the step-aware resolve+act seam: given the current UI step
    (`expect`) and the scanned string, it resolves *what the code is* and performs the
    one right action, returning the new running state for immediate feedback.

    A scan captures the transfer's line objects once (`transfer.lines`) and works off
    that list: the relation isn't re-read after a line update (a parent's cached
    relation is not auto-refreshed when a child changes), so progress and the returned
    line are computed from the same in-memory objects the handlers just updated.

    This is the enterprise picking app, so every call is license-gated automatically
    (the model's module is in `_ENTERPRISE_MODULES`).
    """

    _transient = True
    _verbose_name = "Barcode Picking"

    # =========================================================================
    # READ — what the scanner renders
    # =========================================================================

    @Model.client_callable
    async def ui_config(self):
        """App-level settings the scanner needs on load: which modes are enabled + camera."""
        Configuration = get_model("Configuration")
        return {
            "camera_scanning": bool(await Configuration.get_config("barcode_camera_scanning")),
            # Only offer batch/wave picking when the inventory feature is enabled (it's what
            # gates the batch menus everywhere else).
            "batch_picking": bool(await Configuration.get_config("inventory_use_batch_picking")),
        }

    @Model.client_callable
    async def ui_transfers(self):
        """Open transfers an operator can scan, most recent first, with progress."""
        Transfer = get_model("Transfer")
        out = []
        transfers = await Transfer.filter(state__in=_SCANNABLE_STATES).order_by("id DESC").all()
        for tr in transfers:
            await tr.fetch_related("transfer_type", "lines", "contact")
            planned = sum(l.planned_qty for l in (tr.lines or []))
            done = sum(l.done_qty for l in (tr.lines or []))
            out.append(
                {
                    "id": tr.id,
                    "name": tr.name or "",
                    "state": tr.state,
                    "type": tr.transfer_type.name if tr.transfer_type else "",
                    "move_type": tr.transfer_type.move_type if tr.transfer_type else "",
                    "contact": tr.contact.name if tr.contact else None,
                    "line_count": tr.count_of("lines"),
                    "planned_qty": planned,
                    "done_qty": done,
                }
            )
        return out

    @Model.client_callable
    async def find_transfer(self, raw):
        """Resolve a scanned/typed transfer reference (the barcode on a printed picking or
        delivery slip) to the transfer to open. Returns the id when it's scannable
        (Ready / In Progress), or a clear reason when it isn't (draft / done / not found)."""
        ref = (raw or "").strip()
        if not ref:
            return {"ok": False, "message": t("Empty reference")}
        transfer = await get_model("Transfer").filter(name=ref).first()
        if transfer is None:
            return {"ok": False, "message": t("No transfer “{ref}”", ref=ref)}
        if transfer.state in _SCANNABLE_STATES:
            return {"ok": True, "id": transfer.id, "name": transfer.name}
        return {
            "ok": False,
            "message": t("{name} is {state} — not ready to scan", name=transfer.name, state=transfer.state),
        }

    @Model.client_callable
    async def ui_transfer(self, transfer_id):
        """Full detail for one transfer: its lines and the scan-flow config for its type."""
        transfer = await self._get_transfer(transfer_id)
        await transfer.fetch_related("contact")
        tt = transfer.transfer_type
        lines = list(transfer.lines or [])
        return {
            "id": transfer.id,
            "name": transfer.name or "",
            "state": transfer.state,
            "type": tt.name if tt else "",
            "move_type": tt.move_type if tt else "",
            "contact": transfer.contact.name if transfer.contact else None,
            "scan": {
                "dest": bool(tt and tt.scan_dest),
                "lot": bool(tt and tt.scan_lot),
                "require_package": bool(tt and tt.require_package),
            },
            "lines": [await self._line_dict(l) for l in lines],
            "progress": self._progress(lines),
        }

    # =========================================================================
    # RESOLVE + ACT — the one step-aware scan seam
    # =========================================================================

    @Model.client_callable
    async def scan(self, transfer_id, raw, expect=None, active_line_id=None, qty=None, active_package_id=None):
        """Resolve `raw` and perform the one right action for the current step.

        `expect` is the UI's current step:
          - ``None``      → identify a product and book it onto its line (or a package:
                            move its whole contents, or — in a pack flow — open it as the
                            result container)
          - ``"lot"``     → attach a lot/serial to the active line (books ``qty`` with it)
          - ``"dest"``    → confirm the destination location (putaway)
          - ``"package"`` → open/create the result package to pack into

        ``qty`` carries the pending quantity from a product scan that deferred to a lot
        scan (a tracked line can't record a quantity until it has a lot). ``active_package_id``
        is the open result package in a pack flow; booked lines get it as ``result_package``.

        Returns ``{ok, sound, message, line, next_expect, pending_qty, active_package_id,
        progress}``. ``sound`` drives the beep/haptic; ``next_expect`` tells the UI what
        to prompt for next.
        """
        transfer = await self._get_transfer(transfer_id)
        if transfer.state not in _SCANNABLE_STATES:
            return self._bad(t("This transfer can no longer be scanned."))

        # Capture the line objects once and work off this list (see class docstring).
        lines = list(transfer.lines or [])

        res = await get_model("BarcodeRuleSet").resolve_scan(raw, company_id=transfer.company_id)
        if res.get("errors"):
            return self._bad(res["errors"][0].get("reason", t("Invalid barcode")))

        tt = transfer.transfer_type
        if expect == "lot":
            return await self._scan_lot(tt, lines, res, raw, active_line_id, qty, active_package_id)
        if expect == "dest":
            return await self._scan_dest(lines, res)
        if expect == "package":
            return await self._scan_package(transfer, lines, res, raw)

        # Default step: a product (or a pack of a product) → book it onto its line.
        if res.get("product_variant") or res.get("packaging"):
            return await self._book_product(tt, lines, res, active_package_id)
        if res.get("package"):
            # In a pack flow the scanned package is the result container to pack into;
            # otherwise it's a request to move the whole package's contents in one action.
            if tt and tt.require_package:
                return await self._scan_package(transfer, lines, res, raw)
            return await self._move_package(lines, res["package"])
        if res.get("location"):
            return self._bad(t("Scan a product first."))
        return self._bad(t("Unrecognized barcode."))

    @Model.client_callable
    async def set_line_qty(self, transfer_id, line_id, qty):
        """Set a line's picked quantity directly (not a +1 increment) — the manual path for a
        measured / decimal-UoM line, where scanning a unit at a time doesn't apply (you weigh
        the whole line and enter the value). The entry is rounded to the line UoM's precision
        so a weighed value stores cleanly. Returns the same shape as `scan`."""
        transfer = await self._get_transfer(transfer_id)
        if transfer.state not in _SCANNABLE_STATES:
            return self._bad(t("This transfer can no longer be scanned."))
        lines = list(transfer.lines or [])
        line = self._line_by_id(lines, line_id)
        if line is None:
            return self._bad(t("Line not found on this transfer."))
        try:
            value = float(qty)
        except (TypeError, ValueError):
            return self._bad(t("Enter a valid quantity."))
        if value < 0:
            return self._bad(t("Quantity can't be negative."))
        await line.fetch_related("uom")
        if line.uom:
            value = line.uom.round_qty(value)
        planned = line.planned_qty
        if planned > 0 and value > planned:
            return self._bad(t("Can't pick more than {planned}.", planned=self._fmt(planned)))
        # A lot/serial-tracked line can't record a quantity without its lot — direct entry is
        # for untracked measured goods; send the operator back to the scan flow otherwise.
        if await self._tracking(line) in ("Lot", "Serial") and not line.lot_id:
            return self._bad(t("Scan the lot/serial to record this line."))
        await line.update(done_qty=value)
        return await self._ok(lines, line, None, t("Set {qty}", qty=self._fmt(value)))

    @Model.client_callable
    async def ui_validate(self, transfer_id):
        """Validate the transfer through the existing action (creates moves, ledger, etc.)."""
        transfer = await self._get_transfer(transfer_id)
        result = await transfer.with_ctx(skip_validate_wizard=True).action_validate()
        return await self._validate_answer(transfer_id, result)

    async def _validate_answer(self, transfer_id, result):
        """What the scanner is told once `action_validate` has answered.

        Validation can stop to ask for a step instead of moving the goods. A bridge that
        gives the scanner its own screen for that step answers it here (the quality bridge
        returns the checks to inspect); anything left has no screen on the device, and is
        refused with what it needs — reporting success told the picker the goods had moved
        while nothing had."""
        fresh = await get_model("Transfer").filter(id=transfer_id).first()
        if fresh and fresh.state != "Done" and isinstance(result, dict) and result.get("type") == "wizard":
            raise UserError(
                t(
                    "{transfer} was not validated: it needs {step} first. Open it in "
                    "Inventory to finish it.",
                    transfer=fresh.name or "",
                    step=t(result.get("title") or "another step"),
                )
            )
        return {"ok": True, "state": fresh.state if fresh else "Done", "action": result}

    # =========================================================================
    # BATCH / WAVE PICKING — walk the existing PickingBatch pick list by scan
    # =========================================================================

    @Model.client_callable
    async def ui_batches(self):
        """Picking batches an operator can actually work — released ones only.

        A Draft batch has no pick lines yet: `action_confirm` is what generates them (and
        confirms the child transfers, and validates scope), which is the planner's decision
        to release work to the floor. Listing Draft here offered the picker a batch that
        `action_start` refuses outright — and the scanner auto-starts on open, so it was an
        error toast the moment they tapped it, on a batch with nothing to pick anyway.
        """
        PickingBatch = get_model("PickingBatch")
        out = []
        batches = await PickingBatch.filter(state__in=["In Progress", "Waiting"]).order_by("id DESC").all()
        for b in batches:
            await b.fetch_related("picker", "warehouse")
            out.append(
                {
                    "id": b.id,
                    "name": b.name or "",
                    "state": b.state,
                    "type": b.batch_type,
                    "picker": b.picker.name if b.picker else None,
                    "line_count": b.line_count,
                    "done_line_count": b.done_line_count,
                    "progress": b.progress or 0,
                }
            )
        return out

    @Model.client_callable
    async def ui_batch(self, batch_id):
        """A batch's remaining pick list (in walk order) plus progress."""
        batch = await self._get_batch(batch_id)
        pick_list = await batch.get_pick_list()
        return {
            "id": batch.id,
            "name": batch.name or "",
            "state": batch.state,
            "type": batch.batch_type,
            "pick_list": pick_list,
            "progress": self._batch_progress(batch, pick_list),
        }

    @Model.client_callable
    async def ui_start_batch(self, batch_id):
        """Start the batch for the current operator (drives the existing action).

        Only `Waiting` starts: `action_start` refuses every other state, and an already
        In-Progress batch is simply re-opened (the picker walking back to a batch they left).
        """
        batch = await self._get_batch(batch_id)
        if batch.state == "Waiting":
            await batch.action_start()
        return await self.ui_batch(batch_id)

    @Model.client_callable
    async def batch_scan(self, batch_id, raw, active_line_id=None):
        """Resolve a scan against a batch and pick the matching line.

        A product scan picks the matching pending pick line in full (the common batch
        case — 'pick N of X at this stop'); a location scan acknowledges the stop and
        surfaces the lines waiting there. Partial picks / shortages go through
        `batch_pick` / `batch_skip`.
        """
        batch = await self._get_batch(batch_id)
        if batch.state != "In Progress":
            return self._bad(t("This batch isn't in progress."))

        res = await get_model("BarcodeRuleSet").resolve_scan(raw, company_id=batch.company_id)
        if res.get("errors"):
            return self._bad(res["errors"][0].get("reason", t("Invalid barcode")))

        variant_id = res.get("product_variant")
        if not variant_id and res.get("packaging"):
            variant_id, _ = await self._scanned_packaging(res["packaging"])
            if not variant_id:
                return self._bad(t("That pack barcode covers several variants — scan the variant."))

        # A tote scan switches which container the picker is filling. Checked before the
        # product branch so a cluster pick reads naturally: scan tote, scan its items,
        # scan the next tote. Each pick then drops into the tote in hand.
        if batch.use_totes and res.get("package"):
            tote = await get_model("Package").filter(id=res["package"]).first()
            if tote is None:
                return self._bad(t("Tote not found."))
            await batch.update(current_tote=tote)
            return await self._batch_ok(batch, t("Filling tote {tote}", tote=tote.name))

        if variant_id:
            line = await self._next_batch_line(batch_id, variant_id, active_line_id)
            if line is None:
                return self._bad(t("This product isn't waiting in the batch."))
            if batch.use_totes:
                # Without a tote in hand there is nowhere to sort this unit into, and
                # picking it anyway is what silently produces an unsortable cart.
                await batch.fetch_related("current_tote")
                if not batch.current_tote:
                    return self._bad(t("Scan a tote first — this batch sorts as it picks."))
                await line.assign_tote(batch.current_tote)
            await line.action_pick(line.planned_qty, user=self._current_user())
            return await self._batch_ok(batch, t("Picked {qty}", qty=self._fmt(line.planned_qty)))

        if res.get("location"):
            return await self._batch_ok(batch, t("At location"))
        if batch.use_totes:
            return self._bad(t("Scan a tote, or a product to pick."))
        return self._bad(t("Scan a product to pick."))

    async def batch_pick(self, batch_id, line_id, quantity):
        """Record an explicit pick quantity (pack multiples / partials) for one line."""
        batch = await self._get_batch(batch_id)
        line = await get_model("BatchPickLine").filter(id=line_id, batch=batch_id).first()
        if line is None:
            return self._bad(t("Pick line not found."))
        qty = float(quantity)
        user = self._current_user()
        if batch.use_totes:
            await batch.fetch_related("current_tote")
            if not batch.current_tote:
                return self._bad(t("Scan a tote first — this batch sorts as it picks."))
            await line.assign_tote(batch.current_tote)
        if qty < line.planned_qty:
            await line.action_partial_pick(qty, user=user)
        else:
            await line.action_pick(qty, user=user)
        return await self._batch_ok(batch, t("Picked {qty}", qty=self._fmt(qty)))

    @Model.client_callable
    async def batch_skip(self, batch_id, line_id, reason="Not Found"):
        """Skip a pick line (shortage) via the existing action."""
        batch = await self._get_batch(batch_id)
        line = await get_model("BatchPickLine").filter(id=line_id, batch=batch_id).first()
        if line is None:
            return self._bad(t("Pick line not found."))
        await line.action_skip(reason=reason)
        return await self._batch_ok(batch, t("Skipped"))

    async def _get_batch(self, batch_id):
        batch = await get_model("PickingBatch").filter(id=batch_id).first()
        if not batch:
            raise MissingError(t("Batch {id} not found.", id=batch_id))
        return batch

    async def _next_batch_line(self, batch_id, variant_id, active_line_id):
        """The pending pick line for the variant — the active one if it matches, else the
        earliest by pick sequence."""
        BatchPickLine = get_model("BatchPickLine")
        lines = (
            await BatchPickLine.filter(batch=batch_id, product_variant=variant_id, state__in=["Pending", "In Progress"])
            .order_by("pick_sequence ASC")
            .all()
        )
        if active_line_id:
            for line in lines:
                if line.id == active_line_id:
                    return line
        return lines[0] if lines else None

    def _batch_progress(self, batch, pick_list):
        total = batch.line_count
        done = batch.done_line_count
        return {"lines": total, "lines_done": done, "remaining": len(pick_list)}

    async def _batch_ok(self, batch, message):
        fresh = await self._get_batch(batch.id)
        pick_list = await fresh.get_pick_list()
        return {
            "ok": True,
            "sound": "success",
            "message": message,
            "next": pick_list[0] if pick_list else None,
            "pick_list": pick_list,
            "progress": self._batch_progress(fresh, pick_list),
            "complete": len(pick_list) == 0,
        }

    @staticmethod
    def _current_user():
        env = env_ctx.get()
        return env.user if env and env.user else None

    # =========================================================================
    # INVENTORY COUNT — count by scan against an in-progress InventoryCount
    # =========================================================================

    @Model.client_callable
    async def ui_counts(self):
        """Inventory counts an operator can scan (in progress)."""
        InventoryCount = get_model("InventoryCount")
        out = []
        counts = await InventoryCount.filter(state__eq="In Progress").order_by("id DESC").all()
        for c in counts:
            await c.fetch_related("location")
            out.append(
                {
                    "id": c.id,
                    "name": c.name or "",
                    "type": c.count_type,
                    "location": c.location.complete_name if c.location else None,
                    "blind": c.count_type == "Cycle",
                }
            )
        return out

    @Model.client_callable
    async def ui_count(self, count_id):
        """A count's lines (expected vs counted) and progress."""
        count = await self._get_count(count_id)
        await count.fetch_related("lines")
        lines = [await self._count_line_dict(l, count) for l in (count.lines or [])]
        return {
            "id": count.id,
            "name": count.name or "",
            "type": count.count_type,
            "state": count.state,
            "blind": count.count_type == "Cycle",
            # Several bins: the counter scans a bin first, then what is in it.
            "bins": len({line["bin_id"] for line in lines}) > 1,
            "lines": lines,
            "progress": self._count_progress(count.lines or []),
        }

    @Model.client_callable
    async def count_scan(self, count_id, raw, bin_id=None):
        """Count one scan: increment the matching count line's counted quantity.

        A bin scan says where the counter is standing; products scanned after it are counted
        in that bin (`bin_id`, carried by the client). A pack scan counts the pack quantity;
        a GS1 quantity AI counts that amount; a product not already on the count for that bin
        is added as an unexpected line — an item in the wrong bin is exactly what a whole-bin
        count is for. The first scan of a line sent back for a recount starts it from zero.
        """
        count = await self._get_count(count_id)
        if count.state != "In Progress":
            return self._bad(t("This count isn't in progress."))

        res = await get_model("BarcodeRuleSet").resolve_scan(raw, company_id=count.company_id)
        if res.get("errors"):
            return self._bad(res["errors"][0].get("reason", t("Invalid barcode")))

        if res.get("location") and not res.get("product_variant"):
            location = await get_model("Location").filter(id=res["location"]).first()
            await count.fetch_related("location", "bins")
            covered = [b.id for b in count.bins] if count.bins else None
            if covered is not None and location.id not in covered:
                return self._bad(t("{bin} is not on this count.", bin=location.complete_name or location.name))
            if covered is None and not (location.parent_path or "").startswith(count.location.parent_path or "-"):
                return self._bad(t("{bin} is not on this count.", bin=location.complete_name or location.name))
            name = location.complete_name or location.name
            return {
                "ok": True, "sound": "success", "message": t("Counting {bin}", bin=name),
                "bin": {"id": location.id, "name": name}, "line": None, "progress": None,
            }

        variant_id = res.get("product_variant")
        qty = 1.0
        if not variant_id and res.get("packaging"):
            variant_id, qty = await self._scanned_packaging(res["packaging"])
            if not variant_id:
                return self._bad(t("That pack barcode covers several variants — scan the variant."))
        if res.get("quantity"):
            qty = float(res["quantity"])

        if not variant_id:
            return self._bad(t("Scan a product to count."))

        await count.fetch_related("lines")
        where = bin_id or count.location_id
        lot_id = res.get("lot")
        line = None
        for l in count.lines or []:
            if l.product_variant_id == variant_id and l.location_id == where and (
                not lot_id or l.lot_id == lot_id
            ):
                line = l
                break
        if line is None:
            line = (await get_model("InventoryCountLine").create(
                inventory_count=count.id, product_variant=variant_id, location=where,
                lot=lot_id, counted_qty=0,
            ))[0]
        start = 0 if line.needs_recount else line.counted_qty
        await line.update(counted_qty=start + qty)
        return await self._count_ok(count, line, t("Counted {qty}", qty=self._fmt(qty)))

    @Model.client_callable
    async def count_set(self, count_id, line_id, qty):
        """Set a count line's quantity outright — typing a total instead of scanning each
        unit, or confirming a recount found nothing."""
        count = await self._get_count(count_id)
        if count.state != "In Progress":
            return self._bad(t("This count isn't in progress."))
        line = await get_model("InventoryCountLine").filter(id=line_id, inventory_count=count.id).first()
        if line is None:
            return self._bad(t("Line not found on this count."))
        try:
            quantity = float(qty)
        except (TypeError, ValueError):
            return self._bad(t("Enter a quantity."))
        if quantity < 0:
            return self._bad(t("A count cannot be negative."))
        await line.update(counted_qty=quantity)
        return await self._count_ok(count, line, t("Counted {qty}", qty=self._fmt(quantity)))

    @Model.client_callable
    async def ui_validate_count(self, count_id):
        """Validate the count (applies adjustments via the existing action)."""
        count = await self._get_count(count_id)
        outcome = await count.action_validate()
        fresh = await get_model("InventoryCount").filter(id=count_id).first()
        if isinstance(outcome, dict) and outcome.get("type") == "notify":
            # A blind count sent lines back for a second count: stay on the count.
            return {"ok": False, "message": outcome.get("message"), "state": fresh.state}
        return {"ok": True, "state": fresh.state if fresh else "Done"}

    async def _get_count(self, count_id):
        count = await get_model("InventoryCount").filter(id=count_id).first()
        if not count:
            raise MissingError(t("Count {id} not found.", id=count_id))
        return count

    @staticmethod
    async def _name_and_code(variant):
        """Split the product label into its readable name and its internal reference so the
        scan card can show the code as a subtle tag instead of letting it eat the product
        name. Returns (name, code): the code is the variant's default_code (falling back to
        the product's), and the name is get_display_name with that exact `[code] ` prefix
        stripped — guarded, so if the label format ever changes we just show the full label.
        get_display_name populates display_name and fetches `product`, so both reads below
        are safe."""
        await variant.get_display_name()
        name = variant.display_name or variant.name
        code = variant.default_code or (variant.product.default_code if variant.product else None)
        prefix = f"[{code}] "
        if code and name.startswith(prefix):
            name = name[len(prefix):]
        return name, code

    async def _count_line_dict(self, line, count=None):
        await line.fetch_related("product_variant", "lot", "location", "inventory_count")
        count = count or line.inventory_count
        variant = line.product_variant
        name, code = await self._name_and_code(variant)
        return {
            "id": line.id,
            "product": name,
            "code": code,
            "variant_id": variant.id,
            "image": await variant.get_display_image(),
            "lot": line.lot.name if line.lot else None,
            "bin_id": line.location_id,
            "bin": line.location.complete_name if line.location else None,
            # Blind: the counter is told what they counted, never what the system expects.
            "expected_qty": None if count.count_type == "Cycle" and count.state != "Done" else line.expected_qty,
            "counted_qty": line.counted_qty,
            "needs_recount": line.needs_recount,
            "request_reason": line.request_reason,
        }

    def _count_progress(self, lines):
        # A line is counted once someone gave its quantity — not when it merely holds one
        # (a count that pre-fills current stock starts every line above zero).
        counted = sum(1 for l in lines if l.counted_at)
        return {"lines": len(lines), "lines_counted": counted}

    async def _count_ok(self, count, line, message):
        await count.fetch_related("lines")
        return {
            "ok": True,
            "sound": "success",
            "message": message,
            "line": await self._count_line_dict(line),
            "progress": self._count_progress(count.lines or []),
        }

    # =========================================================================
    # Step handlers
    # =========================================================================

    async def _book_product(self, tt, lines, res, active_package_id=None):
        """Book a scanned product/pack onto the matching transfer line."""
        variant_id = res.get("product_variant")
        qty = 1.0

        if res.get("packaging"):
            pack_variant_id, qty = await self._scanned_packaging(res["packaging"])
            if pack_variant_id:
                variant_id = pack_variant_id
            elif not variant_id:
                return self._bad(t("That pack barcode covers several variants — scan the variant."))

        if res.get("quantity"):
            qty = float(res["quantity"])  # GS1 quantity AI overrides the unit/pack count

        if not variant_id:
            return self._bad(t("Not a product barcode."))

        line = self._match_line(lines, variant_id)
        if line is None:
            return self._bad(t("This product isn't on the transfer."))

        packing = bool(tt and tt.require_package)
        # A pack flow needs a result package open before goods can go into it.
        if packing and not active_package_id:
            return await self._ok(lines, line, "package", t("Scan a package to pack into"), pending_qty=qty)

        tracking = await self._tracking(line)
        if tracking == "Serial":
            qty = 1.0  # a serial is one unit; a single scan books exactly one

        # A GS1 DataMatrix can carry the lot/serial in the same scan.
        carried_lot = None
        if res.get("lot") and tracking in ("Lot", "Serial"):
            carried_lot = await self._resolve_or_create_lot(res["lot"], line, tracking)

        # A tracked line cannot record a quantity without a lot (line validation), so
        # when we don't yet have one, defer the booking to a lot scan and carry the qty.
        need_lot = tracking in ("Lot", "Serial") or (tt and tt.scan_lot)
        if need_lot and not line.lot_id and carried_lot is None:
            return await self._ok(lines, line, "lot", t("Scan lot/serial"), pending_qty=qty)

        vals = {"done_qty": line.done_qty + qty}
        if carried_lot is not None and not line.lot_id:
            vals["lot"] = carried_lot.id
        if packing:
            vals["result_package"] = active_package_id
        await line.update(**vals)

        next_expect = "dest" if (tt and tt.scan_dest) else None
        return await self._ok(lines, line, next_expect, t("Booked {qty}", qty=self._fmt(qty)))

    async def _scan_lot(self, tt, lines, res, raw, active_line_id, qty, active_package_id=None):
        """Capture a lot/serial for the active line and book the pending quantity with it."""
        line = self._line_by_id(lines, active_line_id)
        if line is None:
            return self._bad(t("No active line to attach a lot to."))

        tracking = await self._tracking(line)
        lot_name = (res.get("lot") or raw or "").strip()
        if not lot_name:
            return self._bad(t("Empty lot/serial."))

        lot = await self._resolve_or_create_lot(lot_name, line, tracking)
        if lot is None:
            return self._bad(t("Could not resolve a lot for this product."))

        # Serial numbers are unique — reject a serial already booked on this transfer
        # (the scan-each duplicate guard) so the same unit can't be received twice, on
        # this line or any other.
        if tracking == "Serial" and any((l.lot_id == lot.id) for l in lines):
            return self._bad(t("Serial {name} is already scanned on this transfer.", name=lot_name))

        book = 1.0 if tracking == "Serial" else (qty or 1.0)
        vals = {"lot": lot.id, "done_qty": line.done_qty + book}
        if tt and tt.require_package and active_package_id:
            vals["result_package"] = active_package_id
        await line.update(**vals)

        next_expect = "dest" if (tt and tt.scan_dest) else None
        return await self._ok(lines, line, next_expect, t("Lot {name}", name=lot_name))

    async def _scan_package(self, transfer, lines, res, raw):
        """Open a result package to pack into — an existing one, or a new SSCC/blank label.

        A package the flow opens itself is stamped with the package type the goods imply
        (from the packaging they were ordered in). Without a type the box has no
        dimensions or tare weight, and the shipment it ends up on rates as if it were
        dimensionless — which is how a packed parcel gets under-quoted.
        """
        Package = get_model("Package")
        pkg = None
        if res.get("package"):
            pkg = await Package.filter(id=res["package"]).first()
        if pkg is None:
            name = None
            for tok in res.get("tokens") or []:
                if tok.get("type") == "Package":
                    name = str(tok.get("value") or "").strip()
                    break
            if not name:
                candidate = (raw or "").strip()
                # A plain SSCC/label code makes a good name; a full GS1 element string doesn't.
                if candidate and "\x1d" not in candidate and len(candidate) <= 30:
                    name = candidate
            package_type = await transfer.suggested_package_type(lines)
            if name:
                pkg = await Package.filter(name=name).first() or await Package.create(
                    name=name, package_type=package_type.id if package_type else None
                )
            elif pkg is None:
                # Generated SSCC/sequence name.
                pkg = await Package.create(package_type=package_type.id if package_type else None)
        return await self._ok(
            lines, None, None, t("Packing into {name}", name=pkg.name), active_package_id=pkg.id
        )

    async def _move_package(self, lines, package_id):
        """Move a whole package in one action: book each of its contents onto the
        matching transfer line, carrying the source package and lot."""
        package = await get_model("Package").filter(id=package_id).first()
        if package is None:
            return self._bad(t("Unknown package."))
        await package.fetch_related("stock_levels")
        booked = 0
        for sl in package.stock_levels or []:
            await sl.fetch_related("product_variant", "lot")
            if not sl.product_variant or (sl.quantity) <= 0:
                continue
            line = self._match_line(lines, sl.product_variant.id)
            if line is None:
                continue
            tracking = await self._tracking(line)
            if tracking in ("Lot", "Serial") and not (sl.lot or line.lot_id):
                continue  # cannot book tracked stock without a lot
            vals = {"done_qty": line.done_qty + sl.quantity, "source_package": package_id}
            if sl.lot and not line.lot_id:
                vals["lot"] = sl.lot.id
            await line.update(**vals)
            booked += 1
        if not booked:
            return self._bad(t("Nothing in that package matches this transfer."))
        return await self._ok(lines, None, None, t("Moved package {name}", name=package.name))

    async def _scan_dest(self, lines, res):
        """Confirm a destination location scan for putaway."""
        location_id = res.get("location")
        if not location_id:
            return self._bad(t("Scan a destination location."))
        location = await get_model("Location").filter(id=location_id).first()
        if location is None:
            return self._bad(t("Unknown location."))
        # Set the operator-chosen destination on the open lines that lack one; the
        # existing validation honors it.
        for line in lines:
            if (line.done_qty) > 0 and not line.dest_location_id:
                await line.update(dest_location=location_id)
        return await self._ok(lines, None, None, t("To {name}", name=location.complete_name or location.name))

    async def ui_close_package(self, transfer_id, package_id, nest_into=None):
        """Finish a result package: optionally nest it into a pallet, and return a
        directive to print its label (reuses the base package/SSCC label)."""
        Package = get_model("Package")
        pkg = await Package.filter(id=package_id).first()
        if pkg is None:
            return self._bad(t("Unknown package."))
        if nest_into:
            code = str(nest_into).strip()
            parent = await Package.filter(name=code).first() or await Package.create(name=code)
            await pkg.update(parent_package=parent.id)
        out = {"ok": True, "message": t("Package {name} closed", name=pkg.name), "package": pkg.name}
        report = await get_model("ReportAction").filter(identifier="package_label_print").first()
        if report:
            out["print"] = {"report_id": report.id, "model": "Package", "instance_ids": [package_id]}
        return out

    # =========================================================================
    # Helpers
    # =========================================================================

    async def _get_transfer(self, transfer_id):
        transfer = await get_model("Transfer").filter(id=transfer_id).first()
        if not transfer:
            raise MissingError(t("Transfer {id} not found.", id=transfer_id))
        await transfer.fetch_related("transfer_type", "lines")
        return transfer

    def _match_line(self, lines, variant_id):
        """Prefer a line with remaining demand for the variant; fall back to any line."""
        fallback = None
        for line in lines:
            if line.product_variant_id == variant_id:
                if (line.done_qty) < line.planned_qty:
                    return line
                fallback = fallback or line
        return fallback

    async def _scanned_packaging(self, packaging_id):
        """Resolve a scanned packaging barcode to (variant_id, qty_per_pack).

        variant_id is None when the packaging is template-level on a multi-variant
        product — one barcode cannot say which variant, so the caller asks for a
        variant scan rather than guessing.
        """
        packaging = await get_model("ProductPackaging").filter(id=packaging_id).first()
        if not packaging:
            return None, 1.0
        variant = await packaging.resolve_variant()
        return (variant.id if variant else None), (packaging.qty or 1.0)

    def _line_by_id(self, lines, line_id):
        if not line_id:
            return None
        for line in lines:
            if line.id == line_id:
                return line
        return None

    async def _tracking(self, line):
        await line.fetch_related("product_variant")
        variant = line.product_variant
        if not variant:
            return "None"
        await variant.fetch_related("product")
        product = variant.product
        return (product.tracking if product else "None") or "None"

    async def _resolve_or_create_lot(self, name, line, tracking):
        """Find the lot by name for the line's product, or create it (receipts)."""
        await line.fetch_related("product_variant")
        variant = line.product_variant
        if not variant:
            return None
        await variant.fetch_related("product")
        product = variant.product
        if not product:
            return None
        Lot = get_model("Lot")
        lot = await Lot.filter(name=name, product=product.id).first()
        if lot:
            return lot
        return await Lot.create(name=name, product=product.id, lot_type="Serial" if tracking == "Serial" else "Lot")

    async def _line_dict(self, line):
        await line.fetch_related("product_variant", "lot", "uom", "result_package")
        variant = line.product_variant
        planned = line.planned_qty
        done = line.done_qty
        name, code = await self._name_and_code(variant)
        return {
            "id": line.id,
            "product": name,
            "code": code,
            "variant_id": variant.id,
            "image": await variant.get_display_image(),
            "planned_qty": planned,
            "done_qty": done,
            "remaining_qty": max(0.0, planned - done),
            "uom": line.uom.name if line.uom else "",
            "lot": line.lot.name if line.lot else None,
            "package": line.result_package.name if line.result_package else None,
            "complete": done >= planned and planned > 0,
        }

    def _progress(self, lines):
        planned = sum(l.planned_qty for l in lines)
        done = sum(l.done_qty for l in lines)
        complete = sum(1 for l in lines if (l.done_qty) >= l.planned_qty and (l.planned_qty) > 0)
        return {"lines": len(lines), "lines_complete": complete, "planned_qty": planned, "done_qty": done}

    async def _ok(self, lines, line, next_expect, message, pending_qty=None, active_package_id=None):
        return {
            "ok": True,
            "sound": "success",
            "message": message,
            "line": (await self._line_dict(line)) if line is not None else None,
            "next_expect": next_expect,
            "pending_qty": pending_qty,
            "active_package_id": active_package_id,
            "progress": self._progress(lines),
        }

    def _bad(self, reason):
        return {"ok": False, "sound": "error", "message": reason, "line": None, "next_expect": None, "progress": None}

    @staticmethod
    def _fmt(qty):
        return int(qty) if float(qty).is_integer() else qty
