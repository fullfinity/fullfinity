# SPDX-License-Identifier: Apache-2.0
from datetime import datetime, timedelta

from fullfinity.engine.base import *


def _as_datetime(value):
    """Coerce a value to a naive datetime. Live form UI-effects deliver the picker
    value as an ISO string (not yet type-cast), so computed fields that do datetime
    arithmetic must parse it themselves."""
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        return dt.replace(tzinfo=None) if dt.tzinfo else dt
    return value


def _as_float(value):
    try:
        return float(value) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


class MaintenanceRequest(Model):
    """A unit of maintenance work on a piece of equipment — either Corrective (a
    breakdown/repair) or Preventive (materialised by a plan). It moves across the
    kanban pipeline; closing it either returns the equipment to service or scraps it.
    Opts into collaboration (`_collaborate`) and field-change tracking (`_track`)."""

    _verbose_name = "Maintenance Request"
    _collaborate = True
    _track = True
    _follow_fields = ["technician"]
    _order_by = ["sequence ASC", "scheduled_date ASC", "id DESC"]

    # Where the card sits in its lane. The board writes it on drop (the resequence
    # endpoint renumbers the lane 1..N in the order it shows), so a dropped card stays where
    # it was put instead of snapping back to creation order on the next read. A new record's
    # 0 sorts above every placed one: what was just created is at the top until someone
    # moves it. Not tracked: a drop renumbers every card below it, and twenty "Position
    # changed" lines in twenty change logs would record one gesture as twenty events.
    sequence = Integer(default=0, description="Position", readonly=True, track=False)
    name = Char(max_length=255, required=True, index=True, description="Subject")
    equipment = ManyToOne(
        "Equipment",
        related_name="requests",
        required=True,
        description="Equipment",
        on_delete="RESTRICT",
        searchable=True,
    )
    maintenance_type = Selection(
        choices=["Corrective", "Preventive"],
        default="Corrective",
        max_length=20,
        description="Type",
        hint="Corrective: a breakdown or repair.\nPreventive: scheduled upkeep.",
    )
    stage = ManyToOne(
        "MaintenanceStage",
        related_name="requests",
        description="Stage",
        on_delete="RESTRICT",
        default=lambda self: self._default_stage(),
    )
    # Editable computes: a request starts with its equipment's crew (`compute_assignment`)
    # on every path — the form, a plan's request, the API, an import. A value the caller
    # gives stands; only choosing other equipment derives them again.
    team = ManyToOne(
        "MaintenanceTeam",
        related_name="requests",
        description="Team",
        on_delete="SET NULL",
        calculate="compute_assignment",
        store=True,
        readonly=False,
    )
    technician = ManyToOne(
        "User",
        related_name="assigned_maintenance_requests",
        description="Technician",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
        calculate="compute_assignment",
        store=True,
        readonly=False,
    )
    priority = Selection(
        choices=["Low", "Medium", "High", "Urgent"],
        default="Medium",
        max_length=20,
        description="Priority",
    )

    request_date = Date(default=lambda self: company_today(), description="Request Date")
    scheduled_date = Datetime(
        description="Scheduled Start",
        hint="When the work is planned to start — shown on the maintenance calendar.",
    )
    duration = Float(default=0.0, description="Duration (hours)", hint="Estimated hours of work.")
    scheduled_end = Datetime(
        description="Scheduled End",
        calculate="compute_scheduled_end",
        store=True,
        hint="Planned finish — the scheduled start plus the estimated duration.",
    )
    close_date = Date(description="Closed On", readonly=True)

    description = Text(description="Description")
    instructions = Text(description="Instructions", hint="Checklist or procedure to follow.")

    # Which ROUTINE raised this request — kept for reporting even if the unit is later taken
    # off the plan (which deletes its line). Deliberately not a mirror of `plan_line`: a
    # related field would blank this history the moment that line went away. Set from the
    # line whenever one is given, so the two never disagree.
    plan = ManyToOne(
        "MaintenancePlan",
        related_name="requests",
        description="Preventive Plan",
        on_delete="SET NULL",
        hint="The preventive plan that generated this request (if any).",
    )
    # Which unit's SCHEDULE raised it — the cursor a completion re-anchors.
    plan_line = ManyToOne(
        "MaintenancePlanLine",
        related_name="requests",
        description="Plan Schedule",
        on_delete="SET NULL",
        hint="The equipment's schedule on the preventive plan that generated this request.",
    )
    meter_at_request = Float(
        default=0.0,
        description="Meter at Request",
        hint="Equipment meter reading when this request was raised.",
    )

    # A request is about a piece of equipment, so it belongs to that equipment's company —
    # derive it (equipment is required) rather than defaulting to the acting user's, which
    # would cross companies against the very equipment it references.
    company = ManyToOne(
        "Company",
        related_name="maintenance_requests",
        description="Company",
        on_delete="CASCADE",
        related_field="equipment__company",
    )

    # ------------------------------------------------------------------ computed
    @Model.calculate("scheduled_date", "duration")
    async def compute_scheduled_end(self):
        """Planned finish = scheduled start + estimated duration. Blank until both a
        start and a positive duration are set. Values may arrive as strings during a
        live form UI-effect, so coerce before the arithmetic."""
        for record in self:
            start = _as_datetime(record.scheduled_date)
            hours = _as_float(record.duration)
            if start and hours:
                record.scheduled_end = start + timedelta(hours=hours)
            else:
                record.scheduled_end = None

    @Model.calculate("equipment")
    async def compute_assignment(self):
        """The equipment's Maintenance Team and Default Technician, and the Default Team
        setting when the equipment names no team. Both used to start blank on every path, so
        a breakdown on a machine with a named crew was raised to nobody. With no equipment,
        or equipment that names no technician, the request keeps what it holds."""
        await self.fetch_related("equipment", "equipment__team", "equipment__technician")
        default_team = await self._default_team_setting()
        for request in self:
            unit = request.equipment
            if unit is None:
                request.team = request.team
                request.technician = request.technician
                continue
            team = unit.team
            if team is None and default_team is not None and (
                not default_team.company_id or default_team.company_id == request.company_id
            ):
                # The setting serves every company; a team belonging to one is never handed
                # to another company's request.
                team = default_team
            request.team = team if team is not None else request.team
            request.technician = unit.technician if unit.technician else request.technician

    async def _default_team_setting(self):
        """The Default Team setting (Maintenance → Setup), as a record — read once per page."""
        team_id = await get_model("Configuration").get_config("maintenance_default_team")
        return await get_model("MaintenanceTeam").filter(id=team_id).first() if team_id else None

    # ------------------------------------------------------------------ lifecycle
    async def _default_stage(self):
        stage = await get_model("MaintenanceStage").filter().order_by("sequence ASC").first()
        return stage.id if stage else None

    async def create(cls, records):
        await cls._plan_from_line(records)
        for vals in records:
            # A blank handed in (a plan with no team or technician) is "no value", not an
            # answer: derive it from the equipment.
            for name in ("team", "technician"):
                if name in vals and not vals[name]:
                    vals.pop(name)
        result = await super().create(records)
        for request in result:
            await request._auto_assign()
            await request._sync_equipment_state()
        return result

    async def update(cls, records, **vals):
        """Stamp `close_date` on a move into/out of a closing stage, then reconcile
        the equipment's operational status and let a generating plan re-anchor."""
        stage_obj = None
        if "stage" in vals:
            stage_val = vals["stage"]
            if isinstance(stage_val, Model):
                stage_obj = stage_val
            elif stage_val is not None:
                stage_obj = await get_model("MaintenanceStage").filter(id=stage_val).first()
            if stage_obj is not None and "close_date" not in vals:
                vals["close_date"] = await company_today() if stage_obj.is_done else None

        result = await super().update(records, **vals)

        if "stage" in vals:
            for request in records:
                await request._sync_equipment_state()
                await request.fetch_related("stage", "plan_line")
                if request.stage and request.stage.is_done and request.plan_line:
                    await request.plan_line.on_request_completed(request)
        return result

    # -------------------------------------------------------------------- helpers
    async def _plan_from_line(cls, records):
        """A request raised from a unit's schedule belongs to that schedule's plan: fill
        `plan` from `plan_line` when omitted, and refuse a pair that disagrees."""
        line_ids = {
            (vals["plan_line"].id if isinstance(vals["plan_line"], Model) else vals["plan_line"])
            for vals in records
            if vals.get("plan_line")
        }
        if not line_ids:
            return
        lines = {
            line.id: line
            for line in await get_model("MaintenancePlanLine").filter(id__in=list(line_ids)).all()
        }
        for vals in records:
            if not vals.get("plan_line"):
                continue
            line_id = vals["plan_line"].id if isinstance(vals["plan_line"], Model) else vals["plan_line"]
            line = lines.get(line_id)
            if line is None:
                continue
            given = vals.get("plan")
            if given:
                given_id = given.id if isinstance(given, Model) else given
                if given_id != line.plan_id:
                    raise ValidationError(t("The plan must be the one the equipment's schedule belongs to."))
            else:
                vals["plan"] = line.plan_id

    async def _auto_assign(self):
        """Assign via the team's policy if the request has no technician yet."""
        if self.technician:
            return
        await self.fetch_related("team")
        if not self.team:
            return
        assignee = await self.team.next_assignee()
        if assignee:
            await self.update(technician=assignee)

    async def _sync_equipment_state(self):
        """Reflect the equipment's operational status from its open corrective work.
        A closed request in a scrap stage retires the asset; otherwise any open
        corrective request => Under Maintenance, else Operational. Scrapped is
        terminal and never resurrected by other request churn."""
        await self.fetch_related("equipment", "stage")
        equipment = self.equipment
        if not equipment:
            return

        if self.stage and self.stage.is_done and self.stage.is_scrap:
            if equipment.state != "Scrapped":
                await equipment.update(state="Scrapped")
            return

        if equipment.state == "Scrapped":
            return

        Request = get_model("MaintenanceRequest")
        open_corrective = await Request.filter(
            equipment=equipment,
            maintenance_type="Corrective",
            stage__is_done__eq=False,
        ).count()
        desired = "Under Maintenance" if open_corrective else "Operational"
        if equipment.state != desired:
            await equipment.update(state=desired)

    # --------------------------------------------------------------------- actions
    async def action_start(self):
        """Move the request into the last open (in-progress) stage."""
        Stage = get_model("MaintenanceStage")
        stage = await Stage.filter(is_done=False).order_by("sequence DESC").first()
        if not stage:
            raise UserError("No in-progress stage is configured.")
        await self.update(stage=stage)

    async def action_repair(self):
        """Close the request as repaired — the equipment returns to Operational."""
        Stage = get_model("MaintenanceStage")
        stage = await Stage.filter(is_done=True, is_scrap=False).order_by("sequence ASC").first()
        if not stage:
            raise UserError("No repaired (closing) stage is configured.")
        await self.update(stage=stage)

    async def action_scrap(self):
        """Close the request and scrap the equipment."""
        Stage = get_model("MaintenanceStage")
        stage = await Stage.filter(is_done=True, is_scrap=True).order_by("sequence ASC").first()
        if not stage:
            raise UserError("No scrap (closing) stage is configured.")
        await self.update(stage=stage)

