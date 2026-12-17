# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class QualityCheck(Model):
    """A single check instance, per line (product/lot). Type, mandatory flag, gate policy and
    tolerance are copied from the control point at generation so the gate query and the
    inspection wizard never need to re-join the control point. ``state`` is the gate state."""

    _verbose_name = "Quality Check"
    _track = True
    _order_by = ["name DESC"]

    # A Pass/Fail check is a recorded measurement result and is frozen. The whole deviation
    # and disposition flow operates on an already-decided check, though, so every field that
    # flow writes has to stay open: `override_reason` + `overridden` for a concession,
    # `disposition` (only ever chosen AFTER a failure — freezing it made the field
    # unwritable in the one state it exists for), `rework_count` for the rework tally, and
    # `state` itself (action_pass/action_fail re-stamp it, and Rework returns it to To Do),
    # with `checked_date`, which moves with it.
    _controlled_edits = [{
        "exclusions": [
            "state", "overridden", "override_reason", "disposition", "rework_count",
            "checked_date",
        ],
        "condition": "Q(state__in=['Pass', 'Fail'])",
    }]
    _collaborate = True

    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        calculate="compute_name",
        store=True,
    )
    state = Selection(
        choices=["To Do", "Pass", "Fail"],
        default="To Do",
        max_length=20,
        description="Status",
    )
    control_point = ManyToOne(
        "QualityControlPoint",
        related_name="checks",
        required=True,
        description="Control Point",
        on_delete="CASCADE",
    )

    # --- Copied from the control point at generation ---
    check_type = Selection(
        choices=["Pass-Fail", "Measure", "Instruction"],
        default="Pass-Fail",
        max_length=20,
        description="Type",
    )
    is_mandatory = Boolean(default=True, description="Mandatory")
    gate_policy = Selection(
        choices=["Block", "Warn", "Quarantine"],
        default="Block",
        max_length=20,
        description="Policy",
    )
    tolerance_min = Float(nullable=True, description="Min Tolerance")
    tolerance_max = Float(nullable=True, description="Max Tolerance")
    instruction = Text(description="Instructions")
    uom = ManyToOne(
        "UoM",
        related_name="quality_checks",
        description="Unit of Measure",
        on_delete="SET NULL",
    )

    # --- What is being checked ---
    transfer = ManyToOne(
        "Transfer",
        related_name="quality_checks",
        description="Transfer",
        on_delete="CASCADE",
    )
    transfer_line = ManyToOne(
        "TransferLine",
        related_name="quality_checks",
        description="Transfer Line",
        on_delete="CASCADE",
    )
    location = ManyToOne(
        "Location",
        related_name="quality_checks",
        description="Control Location",
        hint="Where the goods rest while awaiting this check.",
        on_delete="SET NULL",
    )
    # Operational check created against a transfer/MO line — derive the company from
    # its control location so checks isolate per company (NULL only for a location-less
    # check, which stays globally visible as before).
    company = ManyToOne(
        "Company",
        related_name="quality_checks",
        description="Company",
        related_field="location__company",
        on_delete="CASCADE",
    )
    product = ManyToOne(
        "Product",
        related_name="quality_checks",
        description="Product",
        on_delete="SET NULL",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="quality_checks",
        description="Product",
        on_delete="SET NULL",
    )
    lot = ManyToOne(
        "Lot",
        related_name="quality_checks",
        description="Lot/Serial",
        on_delete="SET NULL",
    )

    # --- Result ---
    # Nullable for the same reason as the tolerances: 0.0 is a real reading, so an
    # unmeasured check must be None rather than pretending to a value of zero.
    measured_value = Float(nullable=True, description="Measured Value")
    note = Text(description="Note")
    # What happens to the failed goods. Without this a failed lot has no exit and sits in
    # the control location forever. Base ships the dispositions inventory alone can carry
    # out; bridges contribute theirs (`mrp_quality` → Rework, `purchase_quality` →
    # Return to Vendor) via `_selection_add` rather than base hard-depending on them.
    disposition = Selection(
        choices=["Accept", "Accept with Deviation", "Rework", "Scrap"],
        max_length=30,
        description="Disposition",
        hint="What to do with the goods this check failed. Apply it to carry the decision "
        "out — Rework sends them back to be corrected and re-inspected, Scrap raises a "
        "scrap order, Accept with Deviation releases them as they are.",
    )
    rework_count = Integer(
        default=0,
        readonly=True,
        description="Reworks",
        hint="How many times these goods have been sent back and re-inspected. Without the "
        "tally a unit reworked five times looks identical to one that passed first time.",
    )
    overridden = Boolean(default=False, description="Overridden", readonly=True)
    # The day the current result was recorded — what the Overview's pass rate counts by
    # period. Stamped whenever the check turns Pass or Fail, whichever path records it, and
    # cleared when Rework sends it back to To Do.
    checked_date = Date(description="Checked On", readonly=True)
    override_reason = Text(description="Override Reason")

    # The definition a check carries is the control point's, copied at creation. The gate
    # generator states them explicitly; every other path (seed data, an import, a check
    # raised by hand) states only some — and a check that arrives with no instruction hands
    # the operator a bare title and nothing to inspect against.
    _INHERITED_FROM_POINT = (
        "check_type",
        "is_mandatory",
        "gate_policy",
        "tolerance_min",
        "tolerance_max",
        "instruction",
        "uom",
    )

    async def create(cls, records):
        await cls._inherit_point_definition(records)
        for record in records:
            if record.get("state") in ("Pass", "Fail") and not record.get("checked_date"):
                record["checked_date"] = await company_today()
        return await super().create(records)

    async def update(cls, records, **vals):
        """A check that turns Fail opens its non-conformance alert, whichever path recorded
        the result — the Fail button, the one-check-per-screen inspection wizard, a Measure
        reading scored out of tolerance, or the shop-floor kiosk. Only the button used to,
        so a blocking failure recorded at the gate (the normal way inspections are done)
        held the goods with no alert to decide their disposition on.

        Every result also dates itself (`checked_date`, DERIVED: the day it was recorded),
        and a check sent back to To Do loses its date with its result."""
        if "state" in vals and "checked_date" not in vals:
            vals["checked_date"] = await company_today() if vals["state"] in ("Pass", "Fail") else None
        result = await super().update(records, **vals)
        if vals.get("state") == "Fail":
            for record in records:
                await record._raise_blocking_alert()
        return result

    async def _inherit_point_definition(cls, records):
        """Fill any part of the definition the caller left unstated from the control point."""
        QCP = get_model("QualityControlPoint")
        wanted = {}
        for record in records:
            missing = [f for f in cls._INHERITED_FROM_POINT if record.get(f) is None]
            if not missing:
                continue
            point_id = cls._as_id(record.get("control_point"))
            if point_id:
                wanted.setdefault(point_id, []).append((record, missing))
        if not wanted:
            return
        points = await QCP.filter(id__in=list(wanted)).all()
        for point in points:
            definition = {
                "check_type": point.check_type,
                "is_mandatory": point.is_mandatory,
                "gate_policy": point.gate_policy,
                "tolerance_min": point.tolerance_min,
                "tolerance_max": point.tolerance_max,
                "instruction": point.instruction,
                "uom": point.uom_id,
            }
            for record, missing in wanted.get(point.id, []):
                for field in missing:
                    record[field] = definition[field]

    def _as_id(cls, value):
        """Normalize a relational create value (id, record, or recordset) to an id."""
        if value is None or isinstance(value, int):
            return value
        if isinstance(value, RecordList):
            value = value[0] if len(value) else None
        return value.id if isinstance(value, Model) else None

    # `id` declared: the reference IS the id, which a row only has after its INSERT. Without
    # it the engine computes the name before the INSERT — and every check was named "New".
    @Model.calculate("id", "control_point")
    async def compute_name(self):
        for record in self:
            if not record.id:
                record.name = "New"
                continue
            record.name = f"QC-{str(record.id).zfill(5)}"

    def evaluate(self):
        """Set Pass/Fail from the entered result. Measure is tolerance-driven; Pass-Fail and
        Instruction are set explicitly by the operator action before this is called."""
        if self.check_type == "Measure":
            v = self.measured_value
            lo = self.tolerance_min
            hi = self.tolerance_max
            # Fail closed on an unbounded check. The control point now refuses to save
            # without a bound, but a check carrying neither (older data, or one created
            # straight through the API) would otherwise accept any reading and report Pass —
            # a quality result nobody actually checked anything against.
            if lo is None and hi is None:
                self.state = "Fail"
                return
            in_tol = (
                v is not None
                and (lo is None or v >= lo)
                and (hi is None or v <= hi)
            )
            self.state = "Pass" if in_tol else "Fail"

    @property
    def blocks_release(self):
        """True when this check should hold its line at the gate (Block policy, mandatory,
        not overridden, not yet passed)."""
        return (
            self.is_mandatory
            and not self.overridden
            and self.gate_policy == "Block"
            and self.state in ("To Do", "Fail")
        )

    async def action_pass(self):
        self.state = "Pass"
        await self.save()

    async def action_fail(self):
        self.state = "Fail"
        await self.save()   # update() opens the alert for a blocking failure

    async def _raise_blocking_alert(self):
        """A mandatory Block failure stops the goods moving, so its disposition has to be
        decided and documented — that is what the alert (NCR) is for. Raised only for the
        blocking case: opening one for every routine reject floods the list nobody triages,
        and for those the check itself (state, note, tracked history) is the record.
        Idempotent — re-failing an already-alerted check does not open a second one.

        Runs with the system's authority, like raising the checks themselves: the alert is
        a consequence of the failure, not a choice of whoever recorded it — usually a
        picker or an operator at a kiosk, whose role covers inspecting, not the alert list
        or the quality teams it is routed to."""
        if not (self.is_mandatory and self.gate_policy == "Block"):
            return None
        Alert = get_model("QualityAlert")
        with elevate():
            existing = await Alert.filter(check=self.id).first()
            if existing:
                return existing
            return await self._open_alert(severity="High")

    async def action_raise_alert(self):
        """Open a non-conformance alert by hand — the escape hatch for a failure that is not
        blocking but still needs investigating."""
        Alert = get_model("QualityAlert")
        existing = await Alert.filter(check=self.id).first()
        if existing:
            raise UserError(
                t("Alert {alert} is already open for this check.", alert=existing.name)
            )
        alert = await self._open_alert(severity="Medium")
        return {"type": "close", "reload": True} if alert else None

    async def _open_alert(self, severity):
        Alert = get_model("QualityAlert")
        await self.fetch_related("control_point", "product")
        subject = self.product.name if self.product else (self.name or "")
        point = self.control_point.name if self.control_point else ""
        alert = await Alert.create([{
            "title": t("{point} failed on {subject}", point=point, subject=subject)
            if point else t("Quality failure on {subject}", subject=subject),
            "severity": severity,
            "state": "New",
            "check": self.id,
            "transfer": self.transfer_id,
            "product": self.product_id,
            "team": self.control_point.team_id if self.control_point else None,
            "responsible": self.control_point.responsible_id if self.control_point else None,
        }])
        return alert[0] if alert else None

    async def action_apply_disposition(self):
        """Carry out the recorded disposition. Dispatches on the readable value, so a bridge
        that contributes a choice via `_selection_add` overrides this to handle its own."""
        if not self.disposition:
            raise UserError(t("Choose a disposition first."))
        if self.disposition == "Accept":
            return await self.action_pass()
        if self.disposition == "Accept with Deviation":
            return await self.action_override()
        if self.disposition == "Rework":
            return await self.action_rework()
        if self.disposition == "Scrap":
            return await self.action_scrap()
        raise UserError(
            t("No handler is installed for the '{disposition}' disposition.",
              disposition=self.disposition)
        )

    async def action_rework(self):
        """Send the goods back to be corrected, and re-open the check for re-inspection.

        This is the only way back from a failure. Both gates only ever re-offer checks in
        `To Do`, so a Fail is otherwise terminal — the operator who fixed the problem (or
        who mis-tapped) has no route except asking a manager for a concession. The previous
        reading is cleared because a fresh one will be taken; the tally records that it
        happened, since the audit log is not somewhere anyone reports from.
        """
        if self.state != "Fail":
            raise UserError(t("Only a failed check can be sent back for rework."))
        self.state = "To Do"
        self.measured_value = None
        # A concession releases THIS failure. Sending the goods back for rework retracts
        # that decision — the unit is being corrected rather than accepted as-is — so the
        # release must not carry over onto the fresh reading. Leaving it set produced a
        # check sitting in To Do that every gate already treated as released, so the
        # re-inspection it was sent back for could be skipped entirely.
        self.overridden = False
        self.override_reason = None
        self.rework_count = (self.rework_count) + 1
        await self.save()
        return None

    async def _scrap_source_location(self):
        """Where the failed goods physically are, for a scrap order.

        The control location for an inventory check. Bound elsewhere (manufacturing binds
        to an operation, not a location), a bridge overrides this — returning None means
        "nowhere nameable", and `action_scrap` refuses rather than guessing a warehouse.
        """
        await self.fetch_related("location")
        return self.location

    async def action_scrap(self):
        """Scrap the failed goods out of the control location. Owns the scrap creation for
        the whole module — the alert's Scrap button delegates here rather than rebuilding
        the same product/lot/quantity/location resolution."""
        await self.fetch_related("product_variant", "lot", "transfer_line", "location")
        if not self.product_variant:
            raise UserError(t("This check has no product to scrap."))
        source_location = await self._scrap_source_location()
        if not source_location:
            # Nowhere nameable to take the goods from. Falling through would let ScrapOrder
            # default to the warehouse stock location and move stock out of somewhere the
            # unit isn't. Refuse instead of guessing.
            raise UserError(
                t(
                    "This check is not tied to a stock location, so there is nothing to "
                    "scrap from. Scrap the unit from the work order it is on instead."
                )
            )
        quantity = 1.0
        if self.transfer_line:
            line = self.transfer_line
            quantity = line.done_qty or line.planned_qty or 1.0
        ScrapOrder = get_model("ScrapOrder")
        scrap = await ScrapOrder.create([{
            "product_variant": self.product_variant_id,
            "lot": self.lot_id,
            "quantity": quantity,
            "reason": "Defective",
            "source_location": source_location.id,
        }])
        return scrap[0] if scrap else None

    def user_can_override(self):
        """Does the CURRENT user hold the authority to grant a concession?

        The gate itself, and also what a UI asks before offering the affordance — one
        source of truth, so a kiosk or portal can hide a control it would be refused on
        without re-deriving (and drifting from) the rule. `group_names` is the
        implied-inclusive closure, so core_admin (which implies every app manager) and the
        inventory manager both carry it. Elevated internal callers (install / seed /
        migrations) have no end user and always pass.
        """
        if elevate_ctx.get():
            return True
        env = env_ctx.get()
        if env is None or env.user_id is None:
            return True
        groups = set(env.user_data.get("group_names", []))
        return "quality_manager_group" in groups or "core_admin" in groups

    async def action_override(self):
        """Deviation/concession: release a failed mandatory check anyway, recording who + why
        (via _track). The reason must be entered first.

        Gated on the method, not just the button: inspecting and granting a concession are
        two authorities. Hiding the button would still leave the operator who recorded the
        Fail able to approve their own deviation through the API.
        """
        if not self.user_can_override():
            raise AccessError(
                t(
                    "Only a Quality Manager can release a failed check. Ask them to "
                    "review {check} — the goods stay put until they do.",
                    check=self.name or "",
                )
            )
        if not (self.override_reason or "").strip():
            raise UserError("Enter an override reason before releasing a failed check.")
        self.overridden = True
        await self.save()

    # =========================================================================
    # Recording from a kiosk — the Shop Floor and the Barcode scanner both draw their
    # inspection panel from `kiosk_row` and record through the `kiosk_*` methods, so the
    # two cannot drift apart on what a result means or when one may still be recorded.
    # =========================================================================

    async def kiosk_row(self):
        """The check as an inspection panel shows it."""
        await self.fetch_related("uom", "control_point")
        return {
            "id": self.id,
            "name": self.name,
            # The control point's title is what the operator recognizes ("Assembly Fit &
            # Finish"); `name` is the QC-00001 reference, useful but not a heading.
            "title": self.control_point.name if self.control_point else self.name,
            "check_type": self.check_type,
            "instruction": self.instruction or "",
            "tolerance_min": self.tolerance_min,
            "tolerance_max": self.tolerance_max,
            "uom": self.uom.name if self.uom else "",
            "state": self.state,
            "measured_value": self.measured_value,
            "is_mandatory": self.is_mandatory,
            "gate_policy": self.gate_policy,
            "overridden": self.overridden,
            "override_reason": self.override_reason or "",
            "blocks_release": self.blocks_release,
            "note": self.note or "",
            # Granting a concession is a separate authority from inspecting (see
            # `action_override`). Reported so a panel doesn't offer an operator an override
            # box the write will refuse — the gate still runs server-side.
            "can_override": self.user_can_override(),
        }

    def _refuse_if_overridden(self):
        """An overridden check has had its disposition DECIDED — a manager released the
        failure as a concession, with a reason, and (for a blocking one) an alert to answer
        for it. Re-stamping the result on top of that would leave the record claiming Pass
        while the override reason and the alert say it failed: the state field is
        deliberately left writable for the rework/disposition flow, so the guard belongs
        here. The way back from a failure is rework, which re-opens the check properly."""
        if self.overridden:
            raise UserError(
                t(
                    "{check} was already released by override — its result is on record. "
                    "Send it back for rework to re-inspect.",
                    check=self.name or "",
                )
            )

    async def _kiosk_record(self, state, note):
        self._refuse_if_overridden()
        if note is not None:
            self.note = note
        self.state = state
        await self.save()   # update() dates the result and opens a blocking failure's alert
        return await self.kiosk_row()

    async def kiosk_pass(self, note=None):
        return await self._kiosk_record("Pass", note)

    async def kiosk_fail(self, note=None):
        return await self._kiosk_record("Fail", note)

    async def kiosk_acknowledge(self):
        """An Instruction check is a read-and-confirm step: confirming it is its pass."""
        return await self._kiosk_record("Pass", None)

    async def kiosk_measure(self, value, note=None):
        """Record a reading; the check scores itself against its range."""
        self._refuse_if_overridden()
        if value is None or value == "":
            # No reading is not a reading of zero — scoring it would fail goods nobody
            # measured (and open an alert for them).
            raise UserError(t("Enter the measured value."))
        try:
            self.measured_value = float(value)
        except (TypeError, ValueError):
            raise UserError(t("Enter a valid number."))
        if note is not None:
            self.note = note
        self.evaluate()
        await self.save()
        return await self.kiosk_row()

    async def kiosk_override(self, reason):
        """Release a failed mandatory check as a concession (records who + why)."""
        self.override_reason = reason or ""
        await self.action_override()  # refuses a blank reason, and a user without the authority
        return await self.kiosk_row()
