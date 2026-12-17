# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class BarcodePickingQuality(Model):
    """The quality inspection, inside the barcode scanner.

    Validating a transfer that brings goods to (or takes them out of) a quality-control
    location answers with the inspection wizard. The back office shows it as a modal; the
    scanner had no screen for it and told the operator to go to Inventory. This bridge
    answers that step on the device instead: Validate returns `needs_inspection` with the
    checks the wizard would have walked through, each is recorded with the check's own
    `kiosk_*` methods (the ones the Shop Floor kiosk uses), and `ui_finish_inspection`
    re-runs the validation the way the wizard's last step does — through the same gate, so
    an unrecorded mandatory check or a failed blocking one is refused exactly as it is in
    the back office.
    """

    __inherit__ = "BarcodePicking"

    async def _validate_answer(self, transfer_id, result):
        if (
            isinstance(result, dict)
            and result.get("type") == "wizard"
            and result.get("model") == "QualityCheckWizard"
        ):
            check_ids = (result.get("ctx") or {}).get("check_ids") or []
            return {
                "ok": True,
                "needs_inspection": True,
                "transfer_id": transfer_id,
                "checks": await self._inspection_rows(check_ids),
            }
        return await super()._validate_answer(transfer_id, result)

    @Model.client_callable
    async def ui_finish_inspection(self, transfer_id):
        """Validate once the checks are recorded — the wizard's last step, on the device."""
        transfer = await self._get_transfer(transfer_id)
        result = await transfer.with_ctx(skip_validate_wizard=True)._quality_finalize()
        return await self._validate_answer(transfer_id, result)

    @Model.client_callable
    async def ui_check_pass(self, check_id, note=None):
        return await (await self._inspection_check(check_id)).kiosk_pass(note)

    @Model.client_callable
    async def ui_check_fail(self, check_id, note=None):
        return await (await self._inspection_check(check_id)).kiosk_fail(note)

    @Model.client_callable
    async def ui_check_measure(self, check_id, value, note=None):
        return await (await self._inspection_check(check_id)).kiosk_measure(value, note)

    @Model.client_callable
    async def ui_check_ack(self, check_id):
        return await (await self._inspection_check(check_id)).kiosk_acknowledge()

    @Model.client_callable
    async def ui_check_override(self, check_id, reason):
        return await (await self._inspection_check(check_id)).kiosk_override(reason)

    async def _inspection_rows(self, check_ids):
        if not check_ids:
            return []
        checks = await get_model("QualityCheck").filter(id__in=list(check_ids)).order_by("id ASC").all()
        return [await check.kiosk_row() for check in checks]

    async def _inspection_check(self, check_id):
        check = await get_model("QualityCheck").filter(id=check_id).first()
        if not check:
            raise MissingError(t("Quality check {check_id} not found.", check_id=check_id))
        return check
