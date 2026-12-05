# SPDX-License-Identifier: Apache-2.0
"""Automations — the free rule engine.

An ``AutomationRule`` runs one or more ``AutomationAction``s when a record event fires
on its target model (create / update / delete), on a time condition, or on an inbound
webhook. Rules are compiled into a per-DB in-process index (engine/automation_registry.py)
and dispatched from the base ORM write path (engine/automation_dispatch.py). Every rule
change bumps the durable ``AUTOMATION_REGISTRY_VERSION`` counter so every worker rebuilds
its index on the next request (the same cross-worker mechanism as the model registry).

This lives in ``core`` (always installed), so automations are available on every database
with no separate app to install; the enterprise Builder module layers a visual editor and
advanced action types on top.
"""

import secrets
from datetime import datetime

from fullfinity.engine.base import *

# Fields whose change alters the compiled index (and so must signal a rebuild). Writes that
# touch only bookkeeping fields (last_run) must NOT bump — else the time-cron and every
# firing would force all workers to rebuild the index continuously.
_STRUCTURAL_RULE_FIELDS = {
    "active",
    "company",
    "model",
    "trigger",
    "condition",
    "trigger_fields",
    "run_as",
    "webhook_token",
    "webhook_secret",
}


async def _bump_automation_registry(env):
    """Signal every worker to rebuild its automation index. Bumped INSIDE the write
    transaction on its own connection so it commits atomically with the rule change —
    a peer's very next transaction sees the new version and rebuilds. See
    engine/cache_version.py and the coherence block in engine/db.py."""
    from fullfinity.engine.cache_version import bump_version, AUTOMATION_REGISTRY_VERSION

    if env is not None and env.conn is not None:
        await bump_version(env.conn, AUTOMATION_REGISTRY_VERSION)


# The triggers a RECORD can fire: what a webhook's Add Trigger offers. "On Webhook" is the
# other kind of trigger (an outside system calling in) and has no record to send.
RECORD_TRIGGERS = ["On Creation", "On Update", "On Deletion", "On Time Condition"]


class AutomationRule(Model):
    # Users only ever see "Automation" — the class is AutomationRule to avoid colliding
    # with the enterprise marketing module's own `Automation` model (class names are
    # globally unique in the registry).
    _verbose_name = "Automation"
    _track = True

    name = Char(max_length=255, required=True, description="Name")
    active = Boolean(default=True, description="Active")
    company = ManyToOne(
        "Company",
        related_name="automation_rules",
        on_delete="CASCADE",
        description="Company",
        hint="Leave empty to apply on every company.",
    )
    model = ManyToOne(
        "ModelRegistry",
        related_name="automation_rules",
        on_delete="CASCADE",
        required=True,
        description="Model",
        hint="The model whose records this automation watches.",
        # A junction row is written by linking the two records it joins; it raises no
        # create/update event a rule could watch.
        filter="Q(is_through_table=False)",
    )
    trigger = Selection(
        choices=RECORD_TRIGGERS + ["On Webhook"],
        default="On Creation",
        max_length=40,
        required=True,
        description="Trigger",
    )
    condition = JSON(
        description="Condition",
        hint="A filter the record must match for the automation to run (empty = always).",
    )
    # For "On Update": only fire when one of these field names changes (empty = any field).
    # Stored as a plain list of field-name strings — the visual builder edits it directly.
    trigger_fields = JSON(description="Watched Fields")
    run_as = Selection(
        choices=["Triggering User", "System"],
        default="Triggering User",
        max_length=20,
        description="Run As",
    )

    # ── On Time Condition ─────────────────────────────────────────────────────
    date_field = Char(
        max_length=255,
        description="Trigger Date Field",
        hint="A Date/Datetime field on the record; the automation runs relative to it.",
    )
    delay_number = Integer(default=0, description="Delay")
    delay_unit = Selection(
        choices=["Minutes", "Hours", "Days", "Months"],
        default="Hours",
        max_length=10,
        description="Delay Unit",
    )
    last_run = Datetime(description="Last Run")

    # ── On Webhook (inbound) ──────────────────────────────────────────────────
    # webhook_token is public (it lives in the URL); webhook_secret authenticates the
    # caller via an HMAC signature and must never serialize. The secret is TYPED by the
    # person setting up the sender, the same as an outbound Webhook's: one minted here could
    # never be read back (write_only), so a sender could never sign with it.
    webhook_token = Char(max_length=64, index=True, description="Webhook Token")
    webhook_secret = Char(
        max_length=128,
        write_only=True,
        description="Webhook Secret",
        hint="The sending system signs each call with this secret. Type a new one to change it.",
    )
    webhook_url = Char(
        url=True,
        max_length=1024,
        calculate="_compute_webhook_url",
        store=False,
        description="Webhook URL",
        hint="The address the sending system posts to.",
    )

    actions = OneToMany("AutomationAction", related_name="automation", description="Actions", clone=True)
    logs = OneToMany("AutomationLog", related_name="automation")
    # Non-stored so the History link-button badge is always current on form load (logs are
    # written out-of-band by the dispatcher, which wouldn't refresh a stored count).
    logs_count = Integer(aggregate=Count("logs"), store=False, description="History")

    @Model.calculate("webhook_token")
    async def _compute_webhook_url(self):
        # Absolute: it is copied out of the form into another system. The database is in the
        # path because an outside caller sends no session to pick one (core/routes/webhook_in.py).
        base = await get_base_url()
        db_name = env_ctx.get().db_name
        for record in self:
            record.webhook_url = (
                f"{base}/webhook/in/{db_name}/{record.webhook_token}"
                if base and record.webhook_token else ""
            )

    async def create(cls, records):
        env = env_ctx.get()
        for record in records:
            # A webhook rule's token is DERIVED (it is the rule's address): the caller never
            # supplies one meaningfully, so a missing one is minted.
            if record.get("trigger") == "On Webhook" and not record.get("webhook_token"):
                record["webhook_token"] = secrets.token_urlsafe(24)
        result = await super().create(records)
        await _bump_automation_registry(env)
        return result

    async def update(cls, records, **vals):
        env = env_ctx.get()
        # A model change invalidates the condition, watched fields, date field and every action
        # (they all reference the OLD model's fields). Reset them on the backend so it holds for
        # BOTH the free form save and the visual builder's set_settings — regardless of what
        # the client sent. (The form also clears the scalars on-change via on_model_change for
        # immediate feedback; this is the authoritative safeguard, and it deletes the actions.)
        model_changing = "model" in vals and any(r.model_id != vals["model"] for r in records)
        if model_changing:
            vals["condition"] = None
            vals["trigger_fields"] = None
            vals["date_field"] = None
        result = await super().update(records, **vals)
        # A rule switched to On Webhook after it was first saved needs an address too: create
        # only mints one for a rule that starts as a webhook rule.
        if vals.get("trigger") == "On Webhook":
            for record in records:
                if not record.webhook_token:
                    await record.update(webhook_token=secrets.token_urlsafe(24))
        if model_changing:
            AutomationAction = get_model("AutomationAction")
            for record in records:
                await AutomationAction.filter(automation=record.id).delete()
        if _STRUCTURAL_RULE_FIELDS & set(vals):
            await _bump_automation_registry(env)
        return result

    async def delete(cls, records):
        env = env_ctx.get()
        result = await super().delete(records)
        await _bump_automation_registry(env)
        return result

    @Model.ui_effect("model")
    async def on_model_change(self):
        """Immediate form feedback when the target model changes: clear the condition, watched
        fields and date field (they reference the old model). The actions are reset by update()
        on save — the authoritative safeguard that also covers the visual builder."""
        self.condition = None
        self.trigger_fields = None
        self.date_field = None

    async def action_view_logs(self):
        """Open this automation's run history (the History link-button on the form)."""
        from fullfinity.engine.action_builder import get_action

        return await get_action(
            identifier="automation_log_action", global_filter=f"Q(automation={self.id})"
        )

    async def cron_process(cls):
        """Cron entry point for time-condition automations. Scans active 'On Time
        Condition' rules and queues one background job (`run_for_record`) for each record whose
        `date_field` + delay has elapsed. Registered as a CronJob in
        core/data/automation_cron.yaml; runs elevated as the bot user via the scheduler."""
        from fullfinity.engine.automation_dispatch import run_time_condition_rules

        return await run_time_condition_rules()

    async def run_for_record(self, record_id):
        """One record's time-condition work — a background job queued by `cron_process`."""
        from fullfinity.engine.automation_dispatch import run_time_condition_for

        await run_time_condition_for(self, record_id)


class AutomationAction(Model):
    """A node in an automation's action tree. A flat automation is just root nodes run in
    sequence; branching is children with a `condition` — the dispatcher walks the tree and
    only descends into a child (and its subtree) when the record matches that child's
    condition, so complementary sibling conditions form if/else branches. Self-referential via
    `_parent_field`, the same tree shape the visual flow editor drives."""

    _verbose_name = "Automation Action"
    _parent_field = "parent"

    automation = ManyToOne(
        "AutomationRule",
        related_name="actions",
        on_delete="CASCADE",
        required=True,
        description="Automation",
    )
    parent = ManyToOne(
        "AutomationAction",
        related_name="children",
        on_delete="CASCADE",
        description="Parent Step",
    )
    name = Char(max_length=255, description="Name")
    sequence = Integer(default=10, description="Sequence")
    # Mirror of the parent rule's target model, purely so the branch-condition FilterBuilder
    # in the action drawer knows which model to build a filter against (it reads a sibling
    # field's value). Non-stored/related: resolves from the automation on load and, for a new
    # drawer row, hydrates from the parent context passed to Model.new(). Never edited.
    model = ManyToOne(
        "ModelRegistry",
        related_name="+",
        on_delete="SET NULL",
        related_field="automation__model",
        store=False,
        description="Model",
    )
    # Branch gate: this node and its subtree run only when the record matches this filter
    # (empty = always). A FilterGroup, evaluated like the rule's own condition.
    condition = JSON(description="Branch Condition")
    kind = Selection(
        choices=[
            "Update Record",
            "Create Record",
            "Send Email",
            "Send Webhook",
            "Create Activity",
            "Add Followers",
            "Call Method",
        ],
        default="Update Record",
        max_length=40,
        required=True,
        description="Action",
    )

    # Update Record / Create Record — a {field: value} map. Values are literals or the
    # documented "{{ record.<field> }}" substitution over the triggering record. No code.
    field_values = JSON(description="Field Values")
    # Create Record: the model to create (defaults to the automation's own model).
    create_model = ManyToOne(
        "ModelRegistry",
        related_name="+",
        on_delete="SET NULL",
        description="Create Model",
        # A junction row is written by linking the two records it joins, never created
        # standalone — so it is not something an automation can be pointed at.
        filter="Q(is_through_table=False)",
    )

    # Send Email
    email_template = ManyToOne(
        "EmailTemplate",
        related_name="+",
        on_delete="SET NULL",
        description="Email Template",
        # The email is rendered against the record that triggered the automation, so a
        # template written for a different model resolves none of its placeholders.
        # `model` is this action's copy of the automation's target (related_field above),
        # so the picker narrows as soon as the automation has one.
        filter="Q(model=model)",
    )
    # Picked from the rule's model on the form (one relation deep), never typed.
    recipient_field = Char(
        max_length=255,
        description="Send To",
        hint="The person on the record the email goes to, or a field holding an email address.",
    )

    # Send Webhook
    webhook = ManyToOne("Webhook", related_name="actions", on_delete="SET NULL", description="Webhook")

    # Create Activity
    activity_type = ManyToOne(
        "ActivityType", related_name="+", on_delete="SET NULL", description="Activity Type"
    )
    activity_summary = Char(max_length=255, description="Activity Summary")
    activity_user = ManyToOne(
        "User",
        related_name="+",
        on_delete="SET NULL",
        description="Assign To",
        filter="Q(groups__identifier='core_internal')",
    )
    activity_deadline_days = Integer(default=0, description="Due In (days)")

    # Add Followers — the person on the record (a User or a Contact, one relation deep) who
    # follows it. Followers are Contacts: a User follows through their contact.
    follower_field = Char(
        max_length=255,
        description="Follower",
        hint="The person on the record who starts following it.",
    )

    # Call Method — an instance method surfaced by reflection on the target model.
    method = Char(max_length=255, description="Method")

    async def create(cls, records):
        env = env_ctx.get()
        result = await super().create(records)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(result)
        await cls._validate_actions(result)
        await _bump_automation_registry(env)
        return result

    async def update(cls, records, **vals):
        env = env_ctx.get()
        result = await super().update(records, **vals)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(records, only_fields=set(vals))
        await cls._validate_actions(records)
        await _bump_automation_registry(env)
        return result

    async def delete(cls, records):
        env = env_ctx.get()
        result = await super().delete(records)
        await _bump_automation_registry(env)
        return result

    async def _validate_actions(cls, records):
        """A 'Call Method' action may only name a method the target model surfaces via
        reflection (an instance method it declares itself). Reject anything else on save —
        this is the enforcement point the Builder UI's method picker mirrors."""
        from fullfinity.engine.automation_registry import automation_methods

        for record in records:
            await cls._validate_person_path(record)
            if record.kind != "Call Method":
                continue
            if not record.method:
                raise ValidationError("A 'Call Method' action needs a method to call.")
            await record.fetch_related("automation")
            rule = record.automation
            await rule.fetch_related("model")
            model_name = rule.model.name if rule.model else None
            allowed = automation_methods(model_name) if model_name else {}
            if record.method not in allowed:
                raise ValidationError(
                    t(
                        "'{method}' is not a callable automation method on {model}.",
                        method=record.method,
                        model=model_name,
                    )
                )


    async def _validate_person_path(cls, record):
        """Send To and Follower name a person on the record: a relation to a User or a Contact
        (or, for Send To, a text field holding an address). Anything else resolves to nobody,
        and the action would quietly do nothing on every run. The form offers only these; this
        holds for the API and seed data. (That each segment exists is the reference check's.)"""
        path = {"Send Email": record.recipient_field, "Add Followers": record.follower_field}.get(record.kind)
        if not path:
            return
        await record.fetch_related("automation")
        await record.automation.fetch_related("model")
        if record.automation.model is None:
            return
        field = _path_end(record.automation.model.model, path)
        if field is None:
            return  # an unknown segment: the reference check names it
        is_person = isinstance(field, (ManyToOne, OneToOne)) and field.related_model in ("User", "Contact")
        is_address = record.kind == "Send Email" and isinstance(field, (Char, Text))
        if not (is_person or is_address):
            if record.kind == "Send Email":
                raise ValidationError(t("Send To must be a person on the record or a field holding an email address."))
            raise ValidationError(t("Follower must be a person on the record: a user or a contact."))


def _path_end(model_name, path):
    """The field a dotted path ends on, following to-one relations; None when a segment is
    not a field of the model it is read on."""
    field = None
    current = model_name
    for segment in path.split("."):
        if current is None:
            return None
        field = get_model(current).get_fields().get(segment)
        if field is None:
            return None
        current = field.related_model if isinstance(field, (ManyToOne, OneToOne)) else None
    return field


class AutomationLog(Model):
    _verbose_name = "Automation Log"
    _name_field = "automation"

    automation = ManyToOne(
        "AutomationRule", related_name="logs", on_delete="CASCADE", required=True, description="Automation"
    )
    record_model = Char(max_length=255, description="Model")
    record_id = Integer(nullable=True, description="Record")
    result = Selection(
        choices=["Success", "Error", "Skipped"],
        default="Success",
        max_length=20,
        description="Result",
    )
    error = Text(description="Error")
    run_at = Datetime(default=lambda self: utc_now(), description="Run At")
