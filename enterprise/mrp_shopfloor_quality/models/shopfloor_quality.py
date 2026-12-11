# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.middleware import get_param


class ShopfloorQuality(Model):
    """Surface the manufacturing quality gate inside the shop-floor kiosk.

    The base kiosk (`mrp_shopfloor`) drives the work-order state machine but swallows the
    inspection-wizard action that `mrp_quality` returns from `WorkOrder.action_done` — so on
    the floor, completing a work order with open mandatory checks silently no-ops and the
    operator has no way to run the checks.

    This bridge (installed only when BOTH modules are present) closes that gap without
    reusing the backend modal wizard: `ui_done` reports when inspection is needed, the kiosk
    renders a native touch panel, and the `ui_check_*` methods drive the existing
    `QualityCheck` records directly (same state transitions the wizard performs). When every
    mandatory check is passed or overridden, the kiosk calls `ui_done` again and the work
    order completes through the normal gate.

    Inert when the `mrp_use_quality` feature gate is off — every method falls back to the
    base kiosk behavior.
    """

    __inherit__ = "Shopfloor"

    # =========================================================================
    # READ — augment the work-order card + expose a WO's checks
    # =========================================================================

    async def _wo_dict(self, wo):
        """Add a per-work-order open-check count so the card can flag pending quality."""
        row = await super()._wo_dict(wo)
        row["quality_open"] = 0
        row["quality_total"] = 0
        if await self._mrp_quality_enabled():
            QC = get_model("QualityCheck")
            checks = await QC.filter(work_order=wo.id).all()
            row["quality_total"] = len(checks)
            # "Open" = a mandatory check the operator still has to resolve (not yet passed,
            # not overridden). Covers To-Do and unresolved failures alike.
            row["quality_open"] = sum(
                1 for c in checks if c.is_mandatory and not c.overridden and c.state != "Pass"
            )
        return row

    async def ui_quality_checks(self, work_order_id):
        """Every quality check on a work order, in generation order — the inspection panel's
        data source (and what each `ui_check_*` write returns a fresh row of)."""
        checks = await self._checks_for(work_order_id)
        return [await self._check_dict(c) for c in checks]

    # =========================================================================
    # WRITE — the completion gate + per-check operator actions
    # =========================================================================

    @Model.client_callable
    async def ui_done(self, work_order_id):
        """Complete the work order, but route through inspection first when quality is on.

        When any mandatory check is still open (To-Do) or blocking (a failed Block check that
        hasn't been overridden), return `needs_inspection` with the full check list so the
        kiosk opens its panel instead of blindly calling `action_done` (which would either
        no-op on an open check or raise on a blocking one). Otherwise fall through to the base
        kiosk done, which drives the real gate."""
        if await self._mrp_quality_enabled() and await self._needs_inspection(work_order_id):
            return {
                "needs_inspection": True,
                "work_order_id": work_order_id,
                "checks": await self.ui_quality_checks(work_order_id),
            }
        return await super().ui_done(work_order_id)

    @Model.client_callable
    async def ui_check_pass(self, check_id, note=None):
        check = await self._get_open_check(check_id)
        if note is not None:
            check.note = note
        check.state = "Pass"
        await check.save()
        return await self._check_dict(check)

    @Model.client_callable
    async def ui_check_fail(self, check_id, note=None):
        check = await self._get_open_check(check_id)
        if note is not None:
            check.note = note
        check.state = "Fail"
        await check.save()
        return await self._check_dict(check)

    @Model.client_callable
    async def ui_check_measure(self, check_id, value, note=None):
        """Record a measurement; the check evaluates itself Pass/Fail against its tolerance."""
        check = await self._get_open_check(check_id)
        if note is not None:
            check.note = note
        check.measured_value = value
        check.evaluate()
        await check.save()
        return await self._check_dict(check)

    @Model.client_callable
    async def ui_check_ack(self, check_id):
        """Acknowledge an Instruction check (a read-and-confirm step)."""
        check = await self._get_open_check(check_id)
        check.state = "Pass"
        await check.save()
        return await self._check_dict(check)

    @Model.client_callable
    async def ui_check_override(self, check_id, reason):
        """Release a failed mandatory check as a deviation/concession (records who + why)."""
        check = await self._get_check(check_id)
        check.override_reason = reason or ""
        await check.action_override()  # raises if the reason is blank
        return await self._check_dict(check)

    # =========================================================================
    # Helpers
    # =========================================================================

    async def _mrp_quality_enabled(self):
        return bool(await get_model("Configuration").get_config("mrp_use_quality"))

    async def _checks_for(self, work_order_id):
        QC = get_model("QualityCheck")
        return await QC.filter(work_order=work_order_id).order_by("id ASC").all()

    async def _needs_inspection(self, work_order_id):
        """True when the operator must still address a mandatory check before completion —
        either it's To-Do, or it's a failed Block check awaiting override/scrap. Mirrors the
        `WorkOrder.action_done` gate + block enforcement in `mrp_quality`."""
        for c in await self._checks_for(work_order_id):
            if not c.is_mandatory or c.overridden:
                continue
            if c.state == "To Do" or c.blocks_release:
                return True
        return False

    async def _get_check(self, check_id):
        QC = get_model("QualityCheck")
        check = await QC.filter(id=check_id).first()
        if not check:
            raise MissingError(t("Quality check {check_id} not found.", check_id=check_id))
        return check

    async def _get_open_check(self, check_id):
        """A check the operator may still record a result on.

        An overridden check has had its disposition DECIDED — a manager released the failure
        as a concession, with a reason, and (for a blocking one) an alert to answer for it.
        Re-stamping the result on top of that would leave the record claiming Pass while the
        override reason and the alert say it failed: the state field is deliberately left
        writable for the rework/disposition flow, so the guard belongs here. The way back
        from a failure is rework, which re-opens the check properly and tallies it."""
        check = await self._get_check(check_id)
        if check.overridden:
            raise UserError(
                t(
                    "{check} was already released by override — its result is on record. "
                    "Send it back for rework to re-inspect.",
                    check=check.name or "",
                )
            )
        return check

    async def _check_dict(self, check):
        await check.fetch_related("uom", "control_point")
        return {
            "id": check.id,
            "name": check.name,
            # The control point's title is what the operator recognizes ("Assembly Fit &
            # Finish"); `name` is the QC-00001 reference, useful but not a heading.
            "title": check.control_point.name if check.control_point else check.name,
            "check_type": check.check_type,
            "instruction": check.instruction or "",
            "tolerance_min": check.tolerance_min,
            "tolerance_max": check.tolerance_max,
            "uom": check.uom.name if check.uom else "",
            "state": check.state,
            "measured_value": check.measured_value,
            "is_mandatory": check.is_mandatory,
            "gate_policy": check.gate_policy,
            "overridden": check.overridden,
            "override_reason": check.override_reason or "",
            "blocks_release": check.blocks_release,
            "note": check.note or "",
            # Granting a concession is a separate authority from inspecting (see
            # QualityCheck.action_override). Report it so the panel doesn't offer an operator
            # an override box that the write will refuse — the gate still runs server-side.
            "can_override": check.user_can_override(),
        }
