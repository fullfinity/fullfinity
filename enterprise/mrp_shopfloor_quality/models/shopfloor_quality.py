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
        return [await c.kiosk_row() for c in checks]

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

    # Each records through the check's own kiosk methods (shared with the barcode scanner)
    # and returns the fresh row, so the panel updates in place.

    @Model.client_callable
    async def ui_check_pass(self, check_id, note=None):
        return await (await self._get_check(check_id)).kiosk_pass(note)

    @Model.client_callable
    async def ui_check_fail(self, check_id, note=None):
        return await (await self._get_check(check_id)).kiosk_fail(note)

    @Model.client_callable
    async def ui_check_measure(self, check_id, value, note=None):
        return await (await self._get_check(check_id)).kiosk_measure(value, note)

    @Model.client_callable
    async def ui_check_ack(self, check_id):
        return await (await self._get_check(check_id)).kiosk_acknowledge()

    @Model.client_callable
    async def ui_check_override(self, check_id, reason):
        return await (await self._get_check(check_id)).kiosk_override(reason)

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
