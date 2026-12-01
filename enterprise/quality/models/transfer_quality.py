# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class TransferQuality(Model):
    """Quality checks on transfers, inspected where the goods ARRIVE.

    - **Generation** (when the transfer's lines are built — confirmation, a chain leg being
      promoted, a backorder): if the transfer delivers to a control location (a control
      point's ``control_location``, or — for a point that leaves it blank — any warehouse's
      Quality Control location), each line gets a ``QualityCheck`` for every matching
      control point the frequency selects. The checks are on the transfer from that moment
      (its **Quality Checks** button), so an inspector can record them before anyone
      validates. Lines added later (a split, a lot breakdown) are topped up at Validate.
    - **Arrival gate** (Validate on that transfer): the open checks on the lines being
      received are put in front of the operator in the inspection wizard. A mandatory
      Block or Quarantine check still To Do refuses the validation — the result has to be
      recorded. Its *consequence* is not decided here: failed goods arrive and are held in
      the control location, which is where a disposition (scrap, return, rework) can act
      on them.
    - **Release gate** (Validate on a transfer that takes goods OUT of a control location):
      any check still open on goods that have arrived is prompted, and after inspection a
      mandatory Block check that is unresolved or failed refuses the release, while a
      Quarantine one holds its line back (it falls to a backorder in the control location).

    Inert when no control point binds the location (so installing the module alone changes
    nothing until control points are configured).
    """

    __inherit__ = "Transfer"

    quality_check_count = Integer(
        default=0,
        aggregate=Count("quality_checks"),
        store=False,
        description="Quality Checks",
        hint="The quality checks raised for the goods this transfer brings in.",
    )

    async def _explode_plans(self):
        result = await super()._explode_plans()
        await self._generate_arrival_checks(only_done=False)
        return result

    async def action_validate(self):
        await self.fetch_related("lines", "source_location", "dest_location")
        has_done = any(line.done_qty > 0 for line in (self.lines or []))
        if not has_done:
            # Nothing marked done yet: the base answers with its "mark all done" wizard,
            # which comes back through here once there are quantities to inspect.
            return await super().action_validate()

        arriving = bool(self.dest_location_id) and await self._is_control_location(
            self.dest_location_id
        )
        releasing = bool(self.source_location_id) and await self._is_control_location(
            self.source_location_id
        )

        if arriving:
            await self._generate_arrival_checks(only_done=True)

        if (arriving or releasing) and not self.ctx.get("quality_checks_done"):
            pending = []
            if arriving:
                pending.extend(await self._open_arrival_checks())
            if releasing:
                pending.extend(await self._open_checks_for_release())
            seen = set()
            pending = [c for c in pending if not (c.id in seen or seen.add(c.id))]
            if pending:
                return {
                    "type": "wizard",
                    "model": "QualityCheckWizard",
                    "title": "Quality Inspection",
                    "ctx": {
                        "origin_model": "Transfer",
                        "origin_id": self.id,
                        "check_ids": [c.id for c in pending],
                    },
                }

        if arriving:
            await self._refuse_unrecorded_arrival_checks()
        if releasing:
            await self._hold_blocked_lines()

        result = await super().action_validate()

        if arriving and self.state == "Done":
            await self._settle_arrival_checks()
        return result

    async def action_view_quality_checks(self):
        """Open the checks raised for the goods this transfer brings in."""
        return await get_action(
            identifier="quality_check_action",
            global_filter=f"Q(transfer={self.id})",
        )

    async def action_cancel(self):
        result = await super().action_cancel()
        # Nothing will arrive, so there is nothing to inspect. A recorded result stays —
        # it is history — but a check nobody started would sit in To Do forever.
        if self.state == "Cancelled":
            QC = get_model("QualityCheck")
            with elevate():
                await QC.filter(transfer=self.id, state="To Do").delete()
        return result

    async def _quality_finalize(self):
        """Protocol method the inspection wizard calls on the last check — re-run the gated
        transition, now that checks are recorded, with the bypass flag set.

        Returns whatever the completed validation returned (e.g. auto-printed labels) so
        the inspection wizard can hand that action to the client rather than swallow it.
        """
        return await self.with_ctx(quality_checks_done=True).action_validate()

    # ------------------------------------------------------------------ helpers

    async def _is_control_location(self, location_id):
        return bool(await self._control_points_at(location_id))

    async def _control_points_at(self, location_id):
        """The active control points that fire at ``location_id``.

        A point that names a ``control_location`` fires only there. A point that leaves it
        blank covers **every warehouse's Quality Control location** — the same "blank = any"
        convention the product/category matchers use, so a control point created without
        hunting down the location still works on a Three-Step reception. Points bound to
        another mechanism entirely (``mrp_quality``'s operation / work center) are excluded
        from that fallback; they fire on their own binding.
        """
        QCP = get_model("QualityControlPoint")
        points = await (
            QCP.filter(active=True)
            .filter(Q(control_location=location_id) | Q(control_location__isnull=True))
            .prefetch_related("products", "product_categories", "transfer_types")
            .all()
        )
        # Only points armed for Inventory. A point switched to Work Orders may still carry
        # the control location it was saved with, and matching purely on the FK would fire
        # it here as well as on its work order.
        points = [p for p in points if p.matches_binding("Inventory")]
        matched = [p for p in points if p.control_location_id == location_id]
        generic = [
            p for p in points
            if not p.control_location_id and not p.has_alternate_binding()
        ]
        if generic and await self._is_warehouse_quality_location(location_id):
            matched.extend(generic)
        return matched

    async def _is_warehouse_quality_location(self, location_id):
        Warehouse = get_model("Warehouse")
        return await Warehouse.filter(location_quality=location_id).exists()

    async def _line_product_category(self, line):
        await line.fetch_related("product_variant", "product")
        product = line.product
        if not product and line.product_variant:
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product
        product_id = product.id if product else None
        category_id = None
        if product:
            category_id = product.category_id
        return product, product_id, category_id

    async def _generate_arrival_checks(self, only_done):
        """Raise a check for each line this transfer brings to a control location.

        Runs with the system's authority: the operator receiving the goods is usually a
        warehouse user, and whether the goods get inspected is the control point's decision,
        not a consequence of who happened to confirm the transfer. Idempotent per
        (control point, line), and a line is sampled once: it is marked when it has been
        through, so the top-up at Validate only sees lines that appeared since (a split, a
        lot breakdown) — a line sampled OUT at confirmation is not offered a second chance.
        """
        if not self.dest_location_id:
            return
        QC = get_model("QualityCheck")
        with elevate():
            points = await self._control_points_at(self.dest_location_id)
            if not points:
                return
            lines = await get_model("TransferLine").filter(transfer=self.id).all()
            lines = [line for line in lines if not line.quality_sampled]
            if only_done:
                lines = [line for line in lines if line.done_qty > 0]
            else:
                lines = [line for line in lines if line.planned_qty > 0 or line.done_qty > 0]
            if not lines:
                return
            existing = {
                (c.control_point_id, c.transfer_line_id)
                for c in await QC.filter(
                    transfer_line__in=[line.id for line in lines],
                    control_point__in=[p.id for p in points],
                ).all()
            }
            # Which (point, line) pairs come up, then one sampling call per point: each pair
            # is one occasion of that point, so Periodic/Random sample across every transfer
            # rather than restarting on each one (see `QualityControlPoint.sample`).
            matched = {p.id: [] for p in points}
            for line in lines:
                product, product_id, category_id = await self._line_product_category(line)
                for point in points:
                    if (point.id, line.id) in existing:
                        continue
                    if point.matches_line(product_id, category_id, self.transfer_type_id):
                        matched[point.id].append((line, product_id))
            vals = []
            for point in points:
                pairs = matched[point.id]
                if not pairs:
                    continue
                picks = await point.sample(len(pairs))
                for (line, product_id), selected in zip(pairs, picks):
                    if not selected:
                        continue
                    vals.append({
                        "control_point": point.id,
                        "check_type": point.check_type,
                        "is_mandatory": point.is_mandatory,
                        "gate_policy": point.gate_policy,
                        "tolerance_min": point.tolerance_min,
                        "tolerance_max": point.tolerance_max,
                        "instruction": point.instruction,
                        "uom": point.uom_id,
                        "transfer": self.id,
                        "transfer_line": line.id,
                        "location": self.dest_location_id,
                        "product": product_id,
                        "product_variant": line.product_variant_id,
                        "lot": line.lot_id,
                    })
            if vals:
                await QC.create(vals)
            await get_model("TransferLine").update(lines, quality_sampled=True)

    async def _open_arrival_checks(self):
        """The open checks on the lines this validation actually receives."""
        QC = get_model("QualityCheck")
        line_ids = [line.id for line in (self.lines or []) if line.done_qty > 0]
        if not line_ids:
            return []
        return await QC.filter(
            transfer_line__in=line_ids, overridden=False, state="To Do"
        ).all()

    async def _refuse_unrecorded_arrival_checks(self):
        """A mandatory check that can hold the goods must have a result before they arrive.

        Only the recording is required here. A Fail lets the goods arrive — into the control
        location, where the release gate holds them and a disposition can act on them.
        Refusing the arrival instead would leave failed goods nowhere nameable (still at the
        vendor, on paper), with no location to scrap or return them from. Warn and optional
        checks never refuse: they were offered, and the operator may move on.
        """
        unrecorded = [
            c for c in await self._open_arrival_checks()
            if c.is_mandatory and c.gate_policy in ("Block", "Quarantine")
        ]
        if not unrecorded:
            return
        raise UserError(
            t(
                "Record quality check {checks} before validating — a mandatory check has to "
                "pass or fail before the goods are received.",
                checks=summarize_list(sorted({c.name for c in unrecorded if c.name}), limit=3),
            )
        )

    async def _settle_arrival_checks(self):
        """Bring the transfer's checks in line with what was actually received.

        The lot is only known once the goods are counted in (a receipt types lot names that
        Validate turns into lots), so an open check takes its line's lot now — the release
        gate matches lot by lot. A line that received nothing has nothing to inspect: its
        balance went to a backorder, which raises its own checks, so an unstarted check on
        it is removed rather than left in To Do forever.
        """
        QC = get_model("QualityCheck")
        lines = await get_model("TransferLine").filter(transfer=self.id).all()
        with elevate():
            for line in lines:
                checks = await QC.filter(transfer_line=line.id, state="To Do").all()
                if not checks:
                    continue
                if line.done_qty <= 0:
                    await QC.delete(checks)
                    continue
                stale = [c for c in checks if c.lot_id != line.lot_id]
                if stale:
                    await QC.update(stale, lot=line.lot_id)

    async def _open_checks_for_release(self):
        """Every open check (To Do) on the goods being released from the control location.

        Only checks on goods that have ARRIVED: a receipt raises its checks when it is
        confirmed, and those must not hold — or prompt for — stock that was already on the
        shelf before the receipt came in.

        Deliberately NOT filtered to mandatory. A non-mandatory check that is never put in
        front of anyone is a row nobody will ever action — it was generated, skipped by this
        query, skipped by the hold below, and left To Do forever. Optional means "you are
        asked but it cannot stop you", so it is prompted here and excluded from the hold.
        """
        QC = get_model("QualityCheck")
        pending = []
        for line in self.lines or []:
            query = QC.filter(
                Q(transfer__isnull=True) | Q(transfer__state="Done"),
                location=self.source_location_id,
                product_variant=line.product_variant_id,
                overridden=False,
                state="To Do",
            )
            if line.lot_id:
                query = query.filter(lot=line.lot_id)
            pending.extend(await query.all())
        return pending

    async def _hold_blocked_lines(self):
        """Hold the lines an unresolved mandatory check keeps in the control location.

        The three gate policies are genuinely different outcomes, not one behaviour with
        three labels:

        - **Block** — refuse. The line is held, and if that leaves nothing to move at all
          the transition is refused with the reason (below), because silently doing nothing
          reads to the operator as a broken button.
        - **Quarantine** — hold, but never refuse. The affected line stays in the control
          location awaiting a disposition while the rest of the transfer proceeds; the
          remainder backorders. Goods rest here until someone releases them.
        - **Warn** — record the result and let the goods go. The operator was already
          prompted by the inspection wizard; nothing is held.

        Non-mandatory checks never hold under any policy — see `_open_checks_for_release`.
        """
        QC = get_model("QualityCheck")
        blocking, movable = [], 0
        for line in self.lines or []:
            query = QC.filter(
                Q(transfer__isnull=True) | Q(transfer__state="Done"),
                location=self.source_location_id,
                product_variant=line.product_variant_id,
                is_mandatory=True,
                overridden=False,
                gate_policy__in=["Block", "Quarantine"],
                state__in=["To Do", "Fail"],
            )
            if line.lot_id:
                query = query.filter(lot=line.lot_id)
            held = await query.all()
            if held:
                blocking.extend(held)
                if (line.done_qty) > 0:
                    await line.update(done_qty=0)
            elif (line.done_qty) > 0:
                movable += 1

        if not blocking:
            return

        await self.fetch_related("source_location")
        location = self.source_location.name if self.source_location else ""
        refusing = [c for c in blocking if c.gate_policy == "Block"]

        def _names(checks):
            # Capped: a check list is data, and a message that grows with it is unreadable
            # at ten and impossible at fifty. The checks themselves are on the transfer.
            return summarize_list(sorted({c.name for c in checks if c.name}), limit=3)

        if refusing:
            # Block stops the transfer, not just the line — a partial release would move
            # goods out of a control location while their inspection is still unsettled.
            raise UserError(
                t(
                    "Quality check {checks} has not passed, so nothing leaves {location} — "
                    "it stays until Quality re-inspects, or a Quality Manager overrides.",
                    checks=_names(refusing),
                    location=location,
                )
            )
        if not movable:
            # Quarantine never refuses — but when it has held every line there is nothing
            # left to move, and saying nothing reads as a dead button.
            raise UserError(
                t(
                    "Every line is quarantined in {location} pending {checks}. Record a "
                    "disposition on the check to release, scrap or return the goods.",
                    location=location,
                    checks=_names(blocking),
                )
            )


class TransferLineQuality(Model):
    __inherit__ = "TransferLine"

    # Set once the line has been offered to the control points — so a line sampled out at
    # confirmation is not sampled again when the transfer is validated, which would give
    # every line two chances and skew a Periodic/Random point. Bookkeeping, not shown.
    quality_sampled = Boolean(default=False, readonly=True, description="Quality Sampled")
