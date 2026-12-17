# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import datetime, timedelta, timezone

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.fielddeck import apply_list_captures, serialize_list_captures

# A forgotten on-site timer must not accrue an absurd span.
MAX_WORK_HOURS = 16.0


def _now():
    """Naive UTC now, matching how the platform stores Datetime values."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_datetime(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


class MaintenanceRequestWorkbench(Model):
    """Adds the offline technician **Workbench** to a maintenance request.

    A maintainer works assigned requests from a phone/tablet on the plant floor with no
    connection: a Start/Stop work timer that books actual hours, a meter reading captured
    against the equipment, work-performed notes, proof photos, and a stage progression to
    a closing stage — all queued offline and synced idempotently when signal returns.
    """

    __inherit__ = "MaintenanceRequest"

    # === On-site timer (actual hours worked — distinct from the estimated `duration`) ===
    work_started = Datetime(description="Work Started", readonly=True, clone=False)
    work_ended = Datetime(description="Work Ended", readonly=True, clone=False)
    worked_hours = Float(
        default=0.0,
        description="Worked Hours",
        calculate="compute_worked_hours",
        track=True,
        store=True,
        clone=False,
        hint="Actual hours booked by the on-site timer.",
    )

    work_performed = Text(
        description="Work Performed",
        hint="What the technician actually did (captured on the Workbench).",
    )
    signature = Text(description="Technician Signature", clone=False)
    signed_by = Char(max_length=120, description="Signed By", clone=False)
    photos = JSON(
        default=[],
        description="Proof Photos",
        clone=False,
        hint="Photos captured on the Workbench as proof of completion (downscaled data-URLs).",
    )

    # Idempotency ledger for offline visit sync (see workbench_sync).
    applied_visit_uuids = JSON(default=[], description="Applied Visits", clone=False)

    # =========================================================================
    # Computed
    # =========================================================================
    @Model.calculate("work_started", "work_ended")
    async def compute_worked_hours(self):
        for record in self:
            started = _as_datetime(record.work_started)
            ended = _as_datetime(record.work_ended)
            if started and ended and ended > started:
                hours = (ended - started).total_seconds() / 3600.0
                record.worked_hours = round(min(hours, MAX_WORK_HOURS), 2)
            else:
                record.worked_hours = 0.0

    # =========================================================================
    # FieldDeck BFF — the generic kiosk contract the OfflineWorksheet/FieldDeck renderer
    # calls on any `_fielddeck` model (`<Model>/kiosk_bootstrap`, `<Model>/kiosk_sync`).
    # A maintenance request fills the hooks; the names are model-agnostic on purpose so a
    # new app implements the same contract. (Promotion to a shared `_fielddeck` engine
    # behavior that supplies these for free is the next step; the contract is settled here.)
    # =========================================================================
    @Model.client_callable
    async def kiosk_bootstrap(cls):
        """Everything the FieldDeck client needs: the caller's OPEN maintenance requests — any
        non-closing stage, so New and In Progress alike — each serialized as a field-keyed
        payload, plus the stage list and the completion gates.

        Scope is left to the record rules that already apply to the caller (this runs AS the
        user, not elevated): the technician record rule limits a locked-down technician to
        their assigned/team requests, while a manager/admin sees everything they're permitted
        (multi-company isolation still applies automatically). We deliberately do NOT hard-
        filter on `technician == me` or a date window — that hid in-progress work and showed
        managers almost nothing."""
        env = env_ctx.get()
        user = env.user
        Stage = get_model("MaintenanceStage")
        Request = get_model("MaintenanceRequest")

        requests = (
            await Request.filter(Q(stage__is_done__eq=False))
            .prefetch_related("equipment", "stage")
            .order_by("scheduled_date ASC", "id DESC")
            .limit(200)
            .all()
        )
        jobs = [await r._kiosk_payload() for r in requests]

        stages = await Stage.filter().order_by("sequence ASC").all()
        stage_list = [
            {"id": s.id, "name": s.name, "is_done": s.is_done, "is_scrap": s.is_scrap}
            for s in stages
        ]

        Configuration = get_model("Configuration")
        cid = env.company_id
        data = {
            "user": {"id": user.id, "name": user.name},
            "jobs": jobs,
            # Status model: the request's status lives in the `stage` relation; a job drops off
            # the open list when its stage is any closing (is_done) stage. `status_tokens` let
            # an actionButton's semantic `@done`/`@scrap` resolve to a concrete stage id.
            "stages": stage_list,
            "status_field": "stage",
            "closed_values": [s["id"] for s in stage_list if s["is_done"]],
            "status_tokens": {
                "done": next((s["id"] for s in stage_list if s["is_done"] and not s["is_scrap"]), None),
                "scrap": next((s["id"] for s in stage_list if s["is_done"] and s["is_scrap"]), None),
            },
            "config": {
                "require_photos": bool(
                    await Configuration.get_config("maintenance_workbench_require_photos", cid)
                ),
                "require_signature": bool(
                    await Configuration.get_config("maintenance_workbench_require_signature", cid)
                ),
                "meter_tracking": bool(
                    await Configuration.get_config("maintenance_meter_tracking", cid)
                ),
            },
            # Offline catalogs for `type: list` capture nodes, keyed by name. A bridge (e.g.
            # spare parts) merges its catalogs in below.
            "catalogs": {},
        }
        # Add-on bridges augment the payload — offline catalogs, extra config — without the base
        # knowing they exist. Merge `catalogs` (several bridges may each contribute) rather than
        # letting update() clobber the dict.
        extras = await cls._kiosk_bootstrap_extras()
        data["catalogs"].update(extras.pop("catalogs", {}) or {})
        data.update(extras)
        return data

    async def _kiosk_bootstrap_extras(cls):
        """Extension point: an add-on bridge augments the bootstrap payload (e.g. offline
        catalogs under ``catalogs``). No-op in base."""
        return {}

    async def _kiosk_apply(self, patch):
        """Extension point: an add-on bridge applies extra patch payload (e.g. spare part
        lines) INSIDE the idempotency guard, before the status move. No-op in base."""
        return

    async def _kiosk_payload_extras(self):
        """Extension point: an add-on bridge adds fields to a job's payload (e.g. the parts
        recorded so far). No-op in base."""
        return {}

    async def _kiosk_assert_can_close(self, target_stage_id):
        """Enforce the completion gates server-side when moving to a CLOSING stage — the
        client blocks these too, but the client can be bypassed. No-op for a move to a
        non-closing stage."""
        Stage = get_model("MaintenanceStage")
        stage = await Stage.filter(id=target_stage_id).first()
        if not stage or not stage.is_done:
            return
        Configuration = get_model("Configuration")
        cid = self.company_id
        if await Configuration.get_config("maintenance_workbench_require_photos", cid) and not (self.photos or []):
            raise UserError(t("At least one proof photo is required before closing this request."))
        if await Configuration.get_config("maintenance_workbench_require_signature", cid) and not (self.signature or "").strip():
            raise UserError(t("A technician signature is required before closing this request."))

    async def _kiosk_payload(self):
        """A field-keyed job payload. Each key is a field name; a relation is the framework's
        standard ``{id, display_name}`` shape (so the renderer displays it exactly as a List
        cell does). Meter context is denormalised to flat siblings the meter capture reads."""
        await self.fetch_related("equipment", "stage")
        equipment = self.equipment
        payload = {
            "id": self.id,
            "name": self.name,
            "maintenance_type": self.maintenance_type,
            "priority": self.priority,
            "scheduled_date": self.scheduled_date.isoformat() if self.scheduled_date else None,
            "description": self.description or "",
            "instructions": self.instructions or "",
            "work_performed": self.work_performed or "",
            "signature": self.signature or "",
            "signed_by": self.signed_by or "",
            "work_started": self.work_started.isoformat() if self.work_started else None,
            "work_ended": self.work_ended.isoformat() if self.work_ended else None,
            "worked_hours": self.worked_hours,
            "photos": self.photos or [],
            "stage": {"id": self.stage_id, "display_name": self.stage.name} if self.stage else None,
            "equipment": {"id": self.equipment_id, "display_name": equipment.name} if equipment else None,
            # Meter capture context (the `meter` node reads these by simple sibling name).
            "meter_unit": (equipment.meter_unit or "") if equipment else "",
            "meter_current": (equipment.meter_reading) if equipment else 0.0,
        }
        # Recorded rows for each `type: list` capture (parts, …) + any imperative extras.
        payload.update(await serialize_list_captures(self))
        payload.update(await self._kiosk_payload_extras())
        return payload

    @Model.client_callable
    async def kiosk_sync(cls, record_id, visit_uuid, patch=None):
        """Apply one FieldDeck visit patch to a record, idempotently.

        The client accumulates captures offline (timer, meter reading, notes, photos, a
        status move) into a patch tagged with a client-generated ``visit_uuid`` and syncs it
        here. A patch already applied (same uuid) is a no-op that returns the current server
        state — so a retried/twice-synced patch never double-books.
        """
        Request = get_model("MaintenanceRequest")
        # A cancelled/scrapped request still EXISTS (removal here is a stage move, not an archive
        # — this model isn't archivable), so a technician's offline work still lands on it. Only a
        # genuine HARD delete leaves nothing → MissingError, which the client handles as a terminal
        # "job removed" (discards the queued patch, tells the technician) rather than a stuck sync.
        request = await Request.filter(id=record_id).first()
        if not request:
            raise MissingError(t("Maintenance request {id} not found.", id=record_id))
        applied = list(request.applied_visit_uuids or [])
        if visit_uuid and visit_uuid in applied:
            return await request._kiosk_payload()

        patch = patch or {}

        # 1. Scalar field captures. "in patch" not truthy: starting the timer sends
        #    work_ended=null to CLEAR a prior stop, which a truthy check would drop.
        vals = {}
        if "work_started" in patch:
            vals["work_started"] = _as_datetime(patch["work_started"])
        if "work_ended" in patch:
            vals["work_ended"] = _as_datetime(patch["work_ended"])
        if "work_performed" in patch:
            vals["work_performed"] = patch.get("work_performed") or ""
        if "signature" in patch:
            vals["signature"] = patch.get("signature") or ""
        if "signed_by" in patch:
            vals["signed_by"] = patch.get("signed_by") or ""
        if "photos" in patch:
            vals["photos"] = patch.get("photos") or []
        if vals:
            await request.update(**vals)

        # 2. Meter reading captured against the equipment.
        meter = patch.get("meter_reading")
        if meter is not None and request.equipment_id:
            try:
                value = float(meter)
            except (TypeError, ValueError):
                value = None
            if value is not None:
                Reading = get_model("EquipmentMeterReading")
                await Reading.create(
                    equipment=request.equipment_id, value=value, date=await company_today(request.company_id),
                )

        # 3. Repeated-capture rows (e.g. spare parts) + any imperative add-on extras — BEFORE
        #    the status move so a same-patch close consumes freshly-added parts. Both no-op
        #    unless a bridge declares `_fielddeck_lists` / overrides `_kiosk_apply`.
        await apply_list_captures(request, patch)
        await request._kiosk_apply(patch)

        # 4. Status transition. The client resolves an actionButton's `@done`/`@scrap` token
        #    to a stage id; the existing update() machinery stamps close_date, reconciles the
        #    equipment, re-anchors a plan, and (with the parts bridge) consumes parts.
        target_stage = patch.get("stage")
        if target_stage:
            request = await Request.filter(id=record_id).first()
            if request.stage_id != target_stage:
                await request._kiosk_assert_can_close(target_stage)
                await request.update(stage=target_stage)

        request = await Request.filter(id=record_id).first()
        applied.append(visit_uuid)
        await request.update(applied_visit_uuids=applied)
        return await request._kiosk_payload()
