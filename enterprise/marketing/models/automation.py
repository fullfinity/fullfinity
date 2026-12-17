# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.fields import model_label
from datetime import datetime
import logging

logger = logging.getLogger(__name__)

# The step fields the flow canvas round-trips on save_flow (relations as bare ids under their
# plain field name — campaign, not campaign_id).
_MKT_STEP_SAVE_FIELDS = (
    "name", "step_type", "trigger_type", "interval_number", "interval_unit",
    "campaign", "target_list", "target_tag", "field_to_set", "field_value", "server_action",
    "activity_type", "activity_summary", "assigned_to", "activity_deadline_days",
)


class Automation(Model):
    """A visual multi-step automation over an audience of any model's records. Enrols matching
    records as participants, then walks each through the step tree on schedule — sending
    campaigns, branching on engagement, and taking non-send actions. The send itself always
    reuses `campaign` (an Email step *is* a Campaign delivered to that participant), so the
    automation cron only *schedules*; each queued message is sent by its own background job."""

    _verbose_name = "Automation"
    _order_by = ["created_date DESC"]
    _track = True
    _collaborate = True
    # Nothing locks: Draft/Running/Stopped is a run switch, not a document lifecycle. A
    # running automation is edited live by design (new steps take effect for participants
    # who reach them) and a stopped one can be started again.
    _controlled_edits = []

    name = Char(max_length=255, required=True, description="Name")
    # Required: an automation with no target used to walk Leads without saying so. Leads is
    # now the visible starting choice instead, on the form for the user to change. (The
    # default is also what lets an upgrade fill the blank rows before the column turns NOT
    # NULL.) A model whose module is uninstalled takes its automations with it, like an email
    # route: with the records gone there is nobody left to enrol.
    target_model = ManyToOne(
        "ModelRegistry", related_name="automations", on_delete="CASCADE", description="Target Model",
        required=True,
        default=lambda self: self._default_target_model(),
        # An automation enrols records a person is behind. A junction table holds two
        # foreign keys and nobody to enrol.
        filter="Q(is_through_table=False)",
    )
    audience_filter = JSON(description="Audience Filter")
    # A text field of the target model, picked on the form (it follows the target model, see
    # on_target_model_change). There is no company-wide default: a field name means nothing
    # until the model it belongs to is chosen.
    unique_field = Char(
        max_length=100, description="Dedup Field",
        hint="Field that identifies a person, so they aren't enrolled twice",
    )
    state = Selection(choices=["Draft", "Running", "Stopped"], default="Draft", description="Status")
    # How matching records come in (see _enrolment_candidates): every match on each pass
    # (Scheduled Scan), only records created since the automation first ran (On Creation),
    # records saved since then that match (On Save), or only when someone clicks Enrol Now
    # (Manual). The choice used to be stored and read by nothing — every mode behaved as a
    # scheduled scan.
    enrol_mode = Selection(
        choices=["On Creation", "On Save (enters filter)", "Manual", "Scheduled Scan"],
        description="Enrolment",
        default=lambda self: self._default_setting("marketing_default_enrol_mode"),
    )
    started_at = Datetime(description="Running Since", hint="When the automation first ran")
    company = ManyToOne("Company", related_name="automations", on_delete="CASCADE", description="Company", required=True, default=lambda self: get_user_company(self))

    steps = OneToMany("AutomationStep", "automation", description="Steps", clone=True)
    # Enrolled by the automation's trigger, never by hand.
    participants = OneToMany("AutomationParticipant", "automation", description="Participants", readonly=True)

    # Three counts over one relation — one grouped query with a FILTER clause each.
    participant_count = Integer(
        aggregate=Count("participants"), store=True, description="Participants"
    )
    running_count = Integer(
        aggregate=Count("participants", filter=Q(state="Running")), store=True, description="Running"
    )
    completed_count = Integer(
        aggregate=Count("participants", filter=Q(state="Completed")), store=True, description="Completed"
    )

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(result)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(records, only_fields=set(vals))
        return result


    # -------------------------------------------------------------- helpers

    async def _default_setting(self, setting):
        """A new automation's enrolment mode, from the Marketing settings."""
        return await get_model("Configuration").get_config(setting)

    async def _default_target_model(self):
        return await get_model("ModelRegistry").filter(model="CrmLead").first()

    async def _target_model_name(self) -> str:
        """Which model this automation walks, by name (Target Model is required)."""
        await self.fetch_related("target_model")
        return self.target_model.model

    @Model.ui_effect("target_model")
    async def on_target_model_change(self):
        """The Dedup Field names a field of the target model, so it follows the model: that
        model's `email` text field when it has one, else blank for the user to pick."""
        for record in self:
            record.unique_field = None
            if not record.target_model_id:
                continue
            await record.fetch_related("target_model")
            target = get_model(record.target_model.model)
            if isinstance(target.get_fields().get("email"), (Char, Text)):
                record.unique_field = "email"

    async def _candidate_records(self):
        Model_ = get_model((await self._target_model_name()))
        rows = await Model_.filter().all()
        if not self.audience_filter:
            return rows
        from fullfinity.engine.filter_utils import evaluate_filter_group
        out = []
        for r in rows:
            try:
                if await evaluate_filter_group(self.audience_filter, r):
                    out.append(r)
            except Exception:
                continue
        return out

    async def _root_steps(self):
        await self.fetch_related("steps")
        return [s for s in (self.steps or []) if s.trigger_type == "Beginning" or not s.parent_id]

    async def _resolve_contact(self, record):
        """Best-effort Contact for a target row (for dedup + convenience)."""
        if (await self._target_model_name()) == "Contact":
            return record
        if "contact" in record._fields and record.contact_id:
            await record.fetch_related("contact")
            return record.contact
        return None

    # -------------------------------------------------------------- actions

    # Smart-button openers (the form's Participants/Running/Completed counts are linkButtons).
    async def action_view_running(self):
        return await get_action(identifier="automation_participant_action", global_filter=f"Q(automation={self.id}) & Q(state='Running')")

    async def action_view_completed(self):
        return await get_action(identifier="automation_participant_action", global_filter=f"Q(automation={self.id}) & Q(state='Completed')")

    @Model.client_callable
    async def action_start(self):
        if not await self._root_steps():
            raise UserError("Add at least one starting step before running the automation.")
        await self._check_steps_complete()
        vals = {"state": "Running"}
        if not self.started_at:
            vals["started_at"] = utc_now()
        await self.update(**vals)

    @Model.validate("target_model", "unique_field")
    async def validate_unique_field(self):
        """The Dedup Field must be a stored text field of the target model. Dedup reads it on
        every enrolment pass, so anything else would fail each pass (an unknown field) or
        compare values that identify nobody (an id, a date). The form only offers such
        fields; this holds for the API, seed data and a target model changed afterwards."""
        await self._check_unique_field()

    async def _check_unique_field(self):
        for record in self:
            if not record.unique_field or not record.target_model_id:
                continue
            Model_ = get_model(await record._target_model_name())
            # A question about the model's SHAPE, answered from its fields — not by querying
            # its rows, which the person editing the automation may not be allowed to read.
            field = Model_.get_fields().get(record.unique_field)
            if not isinstance(field, (Char, Text)) or not field.store:
                raise ValidationError(t(
                    "The Dedup Field must be a stored text field of {model}.",
                    model=model_label(Model_),
                ))

    async def _check_steps_complete(self):
        """Refuse to run with a step that could not do its job: a Create Activity step with no
        activity type or nobody to assign it to, a Server Action step with no method, or a Set
        Field step with no field. Such a step used to be skipped in silence on every
        participant."""
        await self.fetch_related("steps")
        for step in self.steps or []:
            name = step.name or step.step_type
            if step.step_type == "Create Activity" and not (step.activity_type_id and step.assigned_to_id):
                raise UserError(t(
                    "The step “{step}” needs an activity type and someone to assign it to.",
                    step=name,
                ))
            if step.step_type == "Server Action" and not step.server_action:
                raise UserError(t("The step “{step}” needs a method to run.", step=name))
            if step.step_type == "Set Field" and not step.field_to_set:
                raise UserError(t("The step “{step}” needs a field to set.", step=name))

    async def _server_action_methods(self):
        """The methods a Server Action step can run on this automation's records, as picker
        options ({value, label, description})."""
        from fullfinity.engine.automation_registry import automation_methods

        methods = automation_methods(await self._target_model_name())
        return [
            {"value": name, "label": info["label"], "description": info["doc"]}
            for name, info in sorted(methods.items(), key=lambda item: item[1]["label"])
        ]

    async def action_enrol_now(self):
        """Enrol every record that matches right now — how a Manual automation takes people
        in (the other modes enrol on each scheduled pass as well)."""
        if self.state != "Running":
            raise UserError("Run the automation before enrolling records.")
        count = await self._enrol_new(manual=True)
        return {
            "type": "notify",
            "message": t_plural("Enrolled {count} record.", "Enrolled {count} records.", count=count),
            "color": "green" if count else "blue",
        }

    @Model.client_callable
    async def action_stop(self):
        await self.update(state="Stopped")

    async def action_open_flow(self):
        """Open the visual flow editor for this automation (full-screen canvas)."""
        return {"type": "url", "url": f"/app/marketing/automation-flow/{self.id}", "target": "self"}

    # -------------------------------------------------------------- flow canvas API
    # These power the visual AutomationFlow view. They live on this enterprise model, which is
    # why they carry no licence check of their own — nor should they. An install past its grace
    # stops the whole backoffice at the door, and this model's own reads and writes are gated
    # under the ORM besides. Nothing is asked in the reusable FlowCanvas component either.

    @Model.client_callable
    async def flow_data(cls, automation_id=None):
        """Render-ready shape for the flow canvas: the automation meta, its step tree as flat
        nodes (parent_id makes the edges), per-step live run counts, the step/trigger palette,
        and the pickers (campaigns/lists/tags) the config panel needs."""
        auto = await cls.filter(id=automation_id).first()
        if not auto:
            return {}
        await auto.fetch_related("steps")
        steps = sorted(auto.steps or [], key=lambda s: (s.parent_id or 0, s.sequence))

        AutomationRun = get_model("AutomationRun")
        counts = {}
        if steps:
            runs = await AutomationRun.filter(step__in=[s.id for s in steps]).all()
            for r in runs:
                c = counts.setdefault(r.step_id, {"scheduled": 0, "processed": 0})
                if r.state == "Scheduled":
                    c["scheduled"] += 1
                elif r.state == "Processed":
                    c["processed"] += 1

        nodes = []
        for s in steps:
            await s.fetch_related("campaign")
            nodes.append({
                "id": s.id,
                "name": s.name or s.step_type,
                "step_type": s.step_type,
                "trigger_type": s.trigger_type,
                "interval_number": s.interval_number,
                "interval_unit": s.interval_unit,
                "parent_id": s.parent_id,
                # Relations are the bare id under their plain field name (campaign, not
                # campaign_id) so the config panel reads and writes the same key on save_flow.
                "campaign": s.campaign_id,
                "campaign_name": s.campaign.name if s.campaign else None,
                "target_list": s.target_list_id,
                "target_tag": s.target_tag_id,
                "field_to_set": s.field_to_set,
                "field_value": s.field_value,
                "server_action": s.server_action,
                "activity_type": s.activity_type_id,
                "activity_summary": s.activity_summary,
                "assigned_to": s.assigned_to_id,
                "activity_deadline_days": s.activity_deadline_days,
                "counts": counts.get(s.id, {"scheduled": 0, "processed": 0}),
            })

        AutomationStep = get_model("AutomationStep")
        options = {
            "campaigns": [{"id": c.id, "name": c.name} for c in await get_model("Campaign").filter().order_by("name ASC").all()],
            "lists": [{"id": l.id, "name": l.name} for l in await get_model("AudienceList").filter(active=True).order_by("name ASC").all()],
            "tags": [{"id": t.id, "name": t.name} for t in await get_model("CrmTag").filter().order_by("name ASC").all()],
            # Create Activity: what kind of activity, and who it is assigned to (people who
            # work in the backoffice — the same pool an activity's own Assign To offers).
            "activity_types": [
                {"id": a.id, "name": a.name}
                for a in await get_model("ActivityType").filter().order_by("name ASC").all()
            ],
            "users": [
                {"id": u.id, "name": u.name}
                for u in await get_model("User").filter(Q(groups__identifier="core_internal")).order_by("name ASC").all()
            ],
            # Server Action: the methods the target model offers to automations — the same
            # reflection that decides, at run time, whether the call is allowed.
            "methods": await auto._server_action_methods(),
        }
        return {
            "automation": {
                "id": auto.id,
                "name": auto.name,
                "state": auto.state,
                "target_model_name": (await auto._target_model_name()),
                "audience_filter": auto.audience_filter,
                "unique_field": auto.unique_field,
                "enrol_mode": auto.enrol_mode,
                "participant_count": auto.participant_count,
                "running_count": auto.running_count,
                "completed_count": auto.completed_count,
            },
            "nodes": nodes,
            "palette": {
                "step_types": list(AutomationStep._fields["step_type"].choices),
                "trigger_types": list(AutomationStep._fields["trigger_type"].choices),
                "interval_units": list(AutomationStep._fields["interval_unit"].choices),
                "enrol_modes": list(cls._fields["enrol_mode"].choices),
            },
            "options": options,
        }

    _SEND_STEP_TYPES = ("Email", "SMS", "WhatsApp")

    async def _ensure_step_campaign(cls, step):
        """A send step is nothing without a campaign to send, so we never leave one empty:
        adding (or switching to) an Email/SMS/WhatsApp step auto-provisions a draft automation
        campaign on the matching channel and links it. The user then designs that campaign."""
        if step.step_type not in cls._SEND_STEP_TYPES or step.campaign_id:
            return
        await step.fetch_related("automation")
        automation = step.automation
        Campaign = get_model("Campaign")
        campaign = (await Campaign.create(
            name=f"{(automation.name if automation else 'Automation')} — {step.name or step.step_type}",
            channel=step.step_type,
            is_automation=True,
            company=automation.company_id if automation else None,
        ))[0]
        await step.update(campaign=campaign.id)

    async def add_step(cls, automation_id=None, parent_id=None, step_type="Email", trigger_type=None):
        """Add a step to the tree — a root (trigger Beginning) when it has no parent, else a
        child (trigger After Previous by default). A send step gets its own campaign provisioned
        immediately so it's never empty. Editing a running automation is allowed; new steps take
        effect for participants who reach them."""
        AutomationStep = get_model("AutomationStep")
        trig = trigger_type or ("Beginning" if not parent_id else "After Previous")
        step = (await AutomationStep.create(
            automation=automation_id, parent=parent_id, step_type=step_type, trigger_type=trig, name=step_type,
        ))[0]
        await cls._ensure_step_campaign(step)
        return {"id": step.id}

    async def update_step(cls, step_id=None, vals=None):
        AutomationStep = get_model("AutomationStep")
        step = await AutomationStep.filter(id=step_id).first()
        if step and vals:
            await step.update(**vals)
            # Switching a step to a send type provisions its campaign too.
            await cls._ensure_step_campaign(step)
        return {"ok": True}

    async def delete_step(cls, step_id=None):
        """Delete a step and its whole subtree (parent is SET NULL, so recurse explicitly)."""
        AutomationStep = get_model("AutomationStep")

        async def _del(sid):
            for child in await AutomationStep.filter(parent=sid).all():
                await _del(child.id)
            s = await AutomationStep.filter(id=sid).first()
            if s:
                await s.delete()

        await _del(step_id)
        return {"ok": True}

    async def set_settings(cls, automation_id=None, vals=None):
        """Update automation-level settings (name / audience_filter / unique_field / enrol_mode)
        from the canvas settings panel."""
        auto = await cls.filter(id=automation_id).first()
        if auto and vals:
            await auto.update(**vals)
        return {"ok": True}

    @Model.client_callable
    async def save_flow(cls, automation_id=None, settings=None, nodes=None):
        """Persist the WHOLE flow in one shot — the explicit-Save path (matches the app's other
        visual builders). Apply settings, then reconcile the step tree: update existing, create
        new (client temp ids like "tmp_3"), delete removed. A send step auto-provisions its
        campaign as usual. Returns fresh flow_data so the client resyncs (temp ids → real ids)."""
        auto = await cls.filter(id=automation_id).first()
        if not auto:
            return {}
        if settings:
            await auto.update(**settings)
        Step = get_model("AutomationStep")
        nodes = nodes or []
        existing_ids = {s.id for s in await Step.filter(automation=automation_id).all()}
        incoming_real = {n["id"] for n in nodes if isinstance(n.get("id"), int)}
        for sid in existing_ids:
            if sid not in incoming_real:
                s = await Step.filter(id=sid).first()
                if s:
                    await s.delete()

        idmap = {}
        remaining = list(nodes)
        guard = 0
        while remaining and guard < 5000:
            guard += 1
            progressed = False
            still = []
            for n in remaining:
                pid = n.get("parent_id")
                if pid is None:
                    real_parent = None
                elif isinstance(pid, int):
                    real_parent = pid
                elif pid in idmap:
                    real_parent = idmap[pid]
                else:
                    still.append(n)
                    continue
                vals = {f: n[f] for f in _MKT_STEP_SAVE_FIELDS if f in n}
                vals["parent"] = real_parent
                nid = n.get("id")
                if isinstance(nid, int) and nid in existing_ids:
                    await Step.filter(id=nid).update(**vals)
                    step = await Step.filter(id=nid).first()
                    idmap[nid] = nid
                else:
                    step = (await Step.create(automation=automation_id, **vals))[0]
                    idmap[nid] = step.id
                await cls._ensure_step_campaign(step)  # a send step provisions its campaign
                progressed = True
            remaining = still
            if not progressed:
                break
        fresh = await cls.flow_data(automation_id=automation_id)
        # Expose the client-id → db-id mapping so a "Design Email" click on a just-created
        # send step can resolve its provisioned campaign without a second round-trip.
        fresh["idmap"] = {str(k): v for k, v in idmap.items()}
        return fresh

    async def stats_data(cls):
        """Portfolio analytics for the Automation Analytics board: aggregate participant KPIs
        + a per-automation funnel (enrolled → running → completed) and step count."""
        AutomationStep = get_model("AutomationStep")
        automations = await cls.filter().order_by("created_date DESC").limit(50).all()
        rows = []
        tot = {"enrolled": 0, "running": 0, "completed": 0}
        for a in automations:
            steps = await AutomationStep.filter(automation=a.id).count()
            enrolled = a.participant_count
            running = a.running_count
            completed = a.completed_count
            rows.append({
                "id": a.id,
                "name": a.name,
                "state": a.state,
                "steps": steps,
                "enrolled": enrolled,
                "running": running,
                "completed": completed,
                "completion_rate": round(100.0 * completed / enrolled, 1) if enrolled else 0.0,
            })
            tot["enrolled"] += enrolled
            tot["running"] += running
            tot["completed"] += completed
        totals = {
            **tot,
            "automation_count": len(rows),
            "running_automations": sum(1 for r in rows if r["state"] == "Running"),
            "completion_rate": round(100.0 * tot["completed"] / tot["enrolled"], 1) if tot["enrolled"] else 0.0,
        }
        return {"totals": totals, "automations": rows}

    @Model.client_callable
    async def audience_count(cls, target_model=None, audience_filter=None):
        """Live count of records that match an audience filter — the "how many will enrol"
        preview in the visual AudienceFilter. Evaluates the filter group the same way the
        enrolment cron does."""
        model_name = target_model or "CrmLead"
        Model_ = get_model(model_name)
        rows = await Model_.filter().all()
        if not audience_filter:
            return {"count": len(rows)}
        from fullfinity.engine.filter_utils import evaluate_filter_group
        n = 0
        for r in rows:
            try:
                if await evaluate_filter_group(audience_filter, r):
                    n += 1
            except Exception:
                continue
        return {"count": n}

    # -------------------------------------------------------------- enrol + walk

    async def _enrolment_candidates(self, manual=False):
        """The matching records this pass may enrol, by the automation's Enrolment mode."""
        if self.enrol_mode == "Manual" and not manual:
            return []
        rows = await self._candidate_records()
        since = self.started_at
        if since and self.enrol_mode == "On Creation":
            return [r for r in rows if r.created_date and r.created_date >= since]
        if since and self.enrol_mode == "On Save (enters filter)":
            return [r for r in rows if r.updated_date and r.updated_date >= since]
        return rows

    async def _dedup_keys(self, ids):
        """{record id: normalised Dedup Field value} for the given target rows (blank values
        are left out — a record with no value identifies nobody and is never a duplicate)."""
        if not self.unique_field or not ids:
            return {}
        Model_ = get_model(await self._target_model_name())
        rows = await Model_.filter(id__in=list(ids)).values_list("id", self.unique_field).all()
        return {rid: str(v).strip().lower() for rid, v in rows if v not in (None, "")}

    async def _enrol_new(self, now=None, batch_cap: int = 500, manual=False):
        """Enrol matching target rows that aren't participants yet, scheduling a run for each
        root step. Capped per pass so a broad filter can't flood the queue in one tick. Root
        runs schedule off the cron's ``now`` so a zero-wait root is due in the same pass.
        A record whose Dedup Field value is already enrolled (a second lead with the same
        email) is skipped."""
        AutomationParticipant = get_model("AutomationParticipant")
        AutomationRun = get_model("AutomationRun")
        now = now or utc_now()

        existing = {p.res_id for p in await AutomationParticipant.filter(automation=self.id).all()}
        roots = await self._root_steps()
        if not roots:
            return 0

        candidates = await self._enrolment_candidates(manual=manual)
        enrolled_keys = set((await self._dedup_keys(existing)).values())
        candidate_keys = await self._dedup_keys([r.id for r in candidates if r.id not in existing])

        enrolled = 0
        for record in candidates:
            if record.id in existing:
                continue
            key = candidate_keys.get(record.id)
            if key and key in enrolled_keys:
                continue
            if enrolled >= batch_cap:
                logger.info("Automation %s enrolment hit the per-pass cap (%d).", self.id, batch_cap)
                break
            contact = await self._resolve_contact(record)
            participant = (await AutomationParticipant.create(
                automation=self.id, res_id=record.id, contact=contact.id if contact else None,
            ))[0]
            for root in roots:
                await AutomationRun.create(
                    participant=participant.id, step=root.id, state="Scheduled",
                    schedule_date=now + root._interval_timedelta(),
                )
            existing.add(record.id)
            if key:
                enrolled_keys.add(key)
            enrolled += 1
        return enrolled

    async def cron_process(cls):
        """The one automation cron: queue each Running automation's enrolment and each due run,
        one background job apiece — a run is its own transaction, so one that fails or takes long
        holds up no other, and what one did is kept whatever happens to the next. A run whose job
        is still waiting is not queued twice. Returns how many runs were queued."""
        running = await cls.filter(state="Running").all()
        waiting = await queued_job_keys([f"automation:{a.id}" for a in running])
        for automation in running:
            if f"automation:{automation.id}" not in waiting:
                await enqueue(automation.enrol_job, key=f"automation:{automation.id}", attempts=1)

        return await cls._queue_due_runs()

    async def _queue_due_runs(cls):
        """Queue a job for each due run that has none waiting. Returns how many."""
        AutomationRun = get_model("AutomationRun")
        due = (
            await AutomationRun.filter(Q(state="Scheduled") & Q(schedule_date__lte=utc_now()))
            .order_by("schedule_date ASC")
            .limit(500)
            .all()
        )
        waiting = await queued_job_keys([f"automation_run:{r.id}" for r in due])
        queued = 0
        for run in due:
            if f"automation_run:{run.id}" not in waiting:
                await enqueue(run.process_job, key=f"automation_run:{run.id}", attempts=1)
                queued += 1
        return queued

    async def enrol_job(self):
        """Enrol new participants into this automation — a background job — and queue the runs
        that made due at once, so a first step does not wait for the next sweep."""
        if self.state == "Running":
            await self._enrol_new(now=utc_now())
            await type(self)._queue_due_runs()

    async def process_run(self, run):
        """Process one due run: its step, then its children. A step that fails is recorded on the
        run as Error, with nothing it did kept."""
        try:
            async with savepoint():
                await self._process_run(run)
        except Exception as e:
            await run.update(state="Error", error_message=str(e), process_date=utc_now())
            logger.exception("Automation run %s failed", run.id)

    async def _process_run(self, run):
        """Evaluate a due run's trigger, execute its step if the condition holds, and schedule
        its children. A failed condition rejects the run (its subtree stops)."""
        AutomationRun = get_model("AutomationRun")
        step = run.step
        participant = run.participant
        record = await self._participant_record(participant)
        if record is None:
            await participant.update(state="Unlinked")
            await run.update(state="Canceled", process_date=utc_now())
            return

        # Per-node extra filter must hold.
        if step.extra_filter:
            from fullfinity.engine.filter_utils import evaluate_filter_group
            # Not caught: a condition that cannot be evaluated used to be IGNORED, so the step
            # ran — an email or SMS to exactly the people it was meant to exclude, recorded as
            # Processed. The run is marked Error with the reason instead (the cron above), and
            # the step does not execute.
            if not await evaluate_filter_group(step.extra_filter, record):
                await run.update(state="Rejected", process_date=utc_now())
                return

        if not await self._trigger_met(run, step, participant):
            await run.update(state="Rejected", process_date=utc_now())
            return

        recipient = await self._execute_step(step, participant, record)
        await run.update(
            state="Processed",
            process_date=utc_now(),
            campaign_recipient=recipient.id if recipient else None,
        )
        await self._schedule_children(step, participant)
        await self._maybe_complete(participant)
        return None

    async def _participant_record(self, participant):
        Model_ = get_model((await self._target_model_name()))
        return await Model_.filter(id=participant.res_id).first()

    async def _parent_run(self, run, step, participant):
        if not step.parent_id:
            return None
        AutomationRun = get_model("AutomationRun")
        return await AutomationRun.filter(
            participant=participant.id, step=step.parent_id, state="Processed"
        ).first()

    async def _trigger_met(self, run, step, participant) -> bool:
        """Whether the step's trigger fires. Engagement triggers read the parent step's send
        (its campaign_recipient); the negative triggers are only decided after the wait."""
        if step.trigger_type in ("Beginning", "After Previous"):
            return True
        parent_run = await self._parent_run(run, step, participant)
        if not parent_run or not parent_run.campaign_recipient_id:
            # No send to branch on → positive triggers can't fire; negative ones hold true.
            return step.trigger_type in ("Not Opened", "Not Clicked")
        await parent_run.fetch_related("campaign_recipient")
        cr = parent_run.campaign_recipient
        if step.trigger_type == "On Reply":
            return await self._recipient_replied(cr)
        mapping = {
            "On Open": cr.opened,
            "On Click": cr.clicked,
            "On Bounce": cr.bounced,
            "Not Opened": not cr.opened,
            "Not Clicked": not cr.clicked,
        }
        return bool(mapping.get(step.trigger_type, True))

    async def _recipient_replied(self, recipient):
        """Whether the participant answered this send. An emailed reply comes back through
        the incoming mail server, which threads it under the message it answers (matched on
        In-Reply-To), so a reply is a message whose parent is this send. The phone-channel
        bridge adds text replies."""
        if not recipient.message_id:
            return False
        return await get_model("Message").filter(parent=recipient.message_id).exists()

    async def _schedule_children(self, step, participant):
        AutomationRun = get_model("AutomationRun")
        await step.fetch_related("children")
        for child in (step.children or []):
            await AutomationRun.create(
                participant=participant.id, step=child.id, state="Scheduled",
                schedule_date=utc_now() + child._interval_timedelta(),
            )

    async def _maybe_complete(self, participant):
        """Mark a participant Completed once they have no more scheduled runs."""
        AutomationRun = get_model("AutomationRun")
        pending = await AutomationRun.filter(participant=participant.id, state="Scheduled").exists()
        if not pending:
            await participant.update(state="Completed")

    # -------------------------------------------------------------- executors

    async def _execute_step(self, step, participant, record):
        """Run one step's action for a participant. Returns the CampaignRecipient for a send
        step (so children can branch on its engagement), else None. Dispatch is explicit on
        the human-readable step_type — no dynamic attribute lookup."""
        kind = step.step_type
        if kind in ("Email", "SMS", "WhatsApp"):
            if not step.campaign_id:
                return None
            await step.fetch_related("campaign")
            return await step.campaign.enqueue_one(record)
        if kind == "Add to List":
            if step.target_list_id and participant.contact_id:
                await step.fetch_related("target_list")
                await step.target_list.subscribe(participant.contact_id)
        elif kind == "Remove from List":
            if step.target_list_id and participant.contact_id:
                ListSubscription = get_model("ListSubscription")
                sub = await ListSubscription.filter(audience_list=step.target_list_id, contact=participant.contact_id).first()
                if sub and not sub.opt_out:
                    await sub.opt_out_of_list("Automation")
        elif kind == "Add Tag":
            if step.target_tag_id and (await self._target_model_name()) == "CrmLead":
                await record.update(tags=[["link", step.target_tag_id]])
        elif kind == "Set Field":
            # A step whose field is missing or gone raises (the run is marked Error with the
            # reason) — it used to do nothing without a word.
            if not step.field_to_set or step.field_to_set not in type(record).get_fields():
                raise UserError(t("The step “{step}” needs a field to set.", step=step.name or kind))
            await record.update(**{step.field_to_set: step.field_value})
        elif kind == "Create Activity":
            await self._create_activity(step, participant, record)
        elif kind == "Create Lead":
            await self._create_lead(step, participant, record)
        elif kind == "Server Action":
            # Only a method the target model offers to automations (the reflection a rule's
            # Call Method action uses) — anything else raises, and the run is marked Error.
            from fullfinity.engine.automation_registry import call_automation_method

            if not step.server_action:
                raise UserError(t("The step “{step}” needs a method to run.", step=step.name or kind))
            await call_automation_method(record, await self._target_model_name(), step.server_action)
        return None

    async def _create_activity(self, step, participant, record):
        """Schedule an activity on the participant's record, for the step's assignee, due
        the step's number of days from now. An incomplete step raises (the run is marked
        Error with the reason) — it used to be skipped without a word."""
        if not step.activity_type_id or not step.assigned_to_id:
            raise UserError(t(
                "The step “{step}” needs an activity type and someone to assign it to.",
                step=step.name or step.step_type,
            ))
        from datetime import timedelta
        Activity = get_model("Activity")
        await Activity.create(
            name=step.activity_summary or (step.name or t("Follow up")),
            activity_type=step.activity_type_id,
            assigned_to=step.assigned_to_id,
            model=(await self._target_model_name()),
            record=record.id,
            deadline=await company_today(self.company_id) + timedelta(days=step.activity_deadline_days),
        )

    async def _create_lead(self, step, participant, record):
        if (await self._target_model_name()) == "CrmLead" or not participant.contact_id:
            return
        CrmLead = get_model("CrmLead")
        await participant.fetch_related("contact")
        contact = participant.contact
        await CrmLead.create(
            name=f"{contact.name} — {self.name}",
            contact=contact.id,
            email_from=contact.email,
        )
