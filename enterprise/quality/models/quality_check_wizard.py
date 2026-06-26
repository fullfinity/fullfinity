from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class QualityCheckWizard(Model):
    """Walks the operator through pending quality checks **one per screen**.

    One union of entry fields (Pass/Fail verdict, numeric measure, acknowledge) is gated in the
    view by ``check_type``. ``action_next``/``action_previous`` **persist** the current result
    onto the ``QualityCheck`` (so Back and resume work and the gate stays consistent), then swap
    the displayed check **in place** via the ``wizard_update`` result type — the modal never
    closes between checks. The last check finalizes the transfer."""

    _transient = True
    _verbose_name = "Quality Inspection"

    # Generic origin so any gating model can reuse this wizard. On the last check the wizard
    # calls the protocol method ``_quality_finalize`` on the origin record (Transfer implements
    # it as a re-validate; the mrp_quality bridge implements it on WorkOrder as action_done).
    origin_model = Char(max_length=64, description="Origin Model")
    origin_id = Integer(description="Origin Id")
    check_ids = JSON(default=[], description="Checks")
    current_index = Integer(default=0, description="Index")

    # --- current check (readonly display) ---
    check_id = Integer(description="Check")
    name = Char(max_length=100, description="Reference", readonly=True)
    check_type = Selection(
        choices=["Pass-Fail", "Measure", "Instruction"],
        default="Pass-Fail",
        max_length=20,
        description="Type",
        readonly=True,
    )
    product_label = Char(max_length=255, description="Product", readonly=True)
    lot_label = Char(max_length=255, description="Lot/Serial", readonly=True)
    instruction = Text(description="Instructions", readonly=True)
    tolerance_min = Float(description="Min", readonly=True)
    tolerance_max = Float(description="Max", readonly=True)
    uom_label = Char(max_length=64, description="UoM", readonly=True)

    # --- entry (one shows per check_type) ---
    result = Selection(choices=["Pass", "Fail"], max_length=10, description="Result")
    measured_value = Float(description="Measured Value")
    acknowledged = Boolean(default=False, description="Acknowledged")
    note = Text(description="Note")

    is_first = Boolean(default=True, readonly=True, description="First")
    is_last = Boolean(default=False, readonly=True, description="Last")

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        context = context or {}
        check_ids = context.get("check_ids") or []
        defaults["origin_model"] = context.get("origin_model")
        defaults["origin_id"] = context.get("origin_id")
        defaults["check_ids"] = check_ids
        defaults["current_index"] = 0
        if check_ids:
            instance = cls()
            values = await instance._load_check(check_ids, 0)
            defaults.update(values)
            defaults["_progress"] = {"index": 1, "total": len(check_ids)}
        return defaults

    async def _load_check(self, check_ids, index) -> dict:
        """Build the display+entry value set for the check at ``index``."""
        QC = get_model("QualityCheck")
        check = await QC.filter(id=check_ids[index]).prefetch_related(
            "product", "lot", "uom"
        ).first()
        total = len(check_ids)
        vals = {
            "current_index": index,
            "check_id": check.id,
            "name": check.name,
            "check_type": check.check_type,
            "product_label": (check.product.name if check.product else "") or "",
            "lot_label": (check.lot.name if check.lot else "") or "",
            "instruction": check.instruction or "",
            "tolerance_min": check.tolerance_min,
            "tolerance_max": check.tolerance_max,
            "uom_label": (check.uom.name if check.uom else "") or "",
            # pre-fill any previously entered result (resume / Back)
            "result": check.state if check.state in ("Pass", "Fail") else None,
            "measured_value": check.measured_value,
            "acknowledged": check.state == "Pass",
            "note": check.note or "",
            "is_first": index == 0,
            "is_last": index == total - 1,
        }
        return vals

    async def _persist_current(self):
        """Write the entered result onto the current QualityCheck and compute Pass/Fail."""
        if not self.check_id:
            return
        QC = get_model("QualityCheck")
        check = await QC.filter(id=self.check_id).first()
        if not check:
            return
        check.note = self.note or ""
        if check.check_type == "Measure":
            check.measured_value = self.measured_value
            check.evaluate()
        elif check.check_type == "Instruction":
            check.state = "Pass" if self.acknowledged else "To Do"
        else:  # Pass-Fail
            if self.result in ("Pass", "Fail"):
                check.state = self.result
        await check.save()

    def _progress(self, index):
        return {"index": index + 1, "total": len(self.check_ids or [])}

    async def action_next(self):
        await self._persist_current()
        ids = self.check_ids or []
        if self.current_index >= len(ids) - 1:
            # last check — finalize the originating transition through the gate
            if self.origin_model and self.origin_id:
                rec = await get_model(self.origin_model).filter(id=self.origin_id).first()
                if rec:
                    await rec._quality_finalize()
            return {"type": "close", "reload": True}
        nxt = self.current_index + 1
        values = await self._load_check(ids, nxt)
        return {"type": "wizard_update", "values": values, "progress": self._progress(nxt)}

    async def action_previous(self):
        await self._persist_current()
        ids = self.check_ids or []
        prev = max(0, self.current_index - 1)
        values = await self._load_check(ids, prev)
        return {"type": "wizard_update", "values": values, "progress": self._progress(prev)}
