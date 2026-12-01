# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.fields import model_label


class AutomationStep(Model):
    """A node in an automation's flow tree. A step waits its interval after its parent
    processes, checks its trigger/condition, then runs its action and schedules its children.
    Self-referential (`_parent_field`) so branches are just children with different triggers
    (e.g. one child ``On Open``, a sibling ``Not Opened``)."""

    _verbose_name = "Automation Step"
    _parent_field = "parent"
    _order_by = ["automation ASC", "sequence ASC"]

    automation = ManyToOne("Automation", related_name="steps", required=True, on_delete="CASCADE", description="Automation")
    name = Char(max_length=255, description="Name")
    parent = ManyToOne("AutomationStep", related_name="children", on_delete="SET NULL", description="Parent Step")
    sequence = Integer(default=10, description="Sequence")

    step_type = Selection(
        choices=[
            "Email",
            "SMS",
            "WhatsApp",
            "Add to List",
            "Remove from List",
            "Add Tag",
            "Set Field",
            "Create Activity",
            "Create Lead",
            "Server Action",
        ],
        default="Email",
        description="Action",
    )
    trigger_type = Selection(
        choices=[
            "Beginning",
            "After Previous",
            "On Open",
            "On Click",
            "On Reply",
            "On Bounce",
            "Not Opened",
            "Not Clicked",
        ],
        default="After Previous",
        description="Trigger",
    )
    interval_number = Integer(default=0, description="Wait")
    interval_unit = Selection(
        choices=["Hours", "Days", "Weeks", "Months"], default="Days", description="Wait Unit",
    )
    extra_filter = JSON(description="Extra Filter")

    # Type-specific configuration.
    campaign = ManyToOne("Campaign", related_name="automation_steps", on_delete="SET NULL", description="Campaign")
    target_list = ManyToOne("AudienceList", related_name="automation_steps", on_delete="SET NULL", description="List")
    target_tag = ManyToOne("CrmTag", related_name="automation_steps", on_delete="SET NULL", description="Tag")
    field_to_set = Char(max_length=255, description="Field")
    field_value = Char(max_length=1024, description="Value")
    activity_type = ManyToOne("ActivityType", related_name="automation_steps", on_delete="SET NULL", description="Activity Type")
    activity_summary = Char(max_length=255, description="Activity Summary")
    assigned_to = ManyToOne(
        "User", related_name="automation_steps", on_delete="SET NULL", description="Assign To",
        filter="Q(groups__identifier='core_internal')",
    )
    activity_deadline_days = Integer(
        default=0, description="Due In (days)",
        hint="Days after the step runs that the activity is due (0 = the same day).",
    )
    # A method of the target model, by name — only one the model offers to automations
    # (engine automation_methods), checked when it is set and again when it runs.
    server_action = Char(
        max_length=255, description="Method",
        hint="A method of the automation's records, run on each participant's record.",
    )

    async def create(cls, records):
        if any(record.get("server_action") for record in records):
            cls._check_may_set_server_action()
        result = await super().create(records)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(result)
        await cls._check_server_actions(result)
        return result

    async def update(cls, records, **vals):
        if vals.get("server_action") and any(r.server_action != vals["server_action"] for r in records):
            cls._check_may_set_server_action()
        result = await super().update(records, **vals)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(records, only_fields=set(vals))
        if "server_action" in vals or "step_type" in vals:
            await cls._check_server_actions(records)
        return result

    def _check_may_set_server_action(cls):
        """Choosing which method a Server Action step runs is an administrator's decision:
        the step runs it for every participant from the scheduled job, with no user's
        permissions in the way — the authority a rule's Call Method action requires (only
        administrators edit those). A Marketing User can still build, run and edit every
        other part of the flow, including saving it with an existing Server Action step."""
        if elevate_ctx.get():
            return
        from fullfinity.engine.utils import ADMIN_GROUP_IDENTIFIER, get_current_user_group_identifiers

        if ADMIN_GROUP_IDENTIFIER not in get_current_user_group_identifiers():
            raise AccessError("Only an administrator can choose the method a Server Action step runs.")

    async def _check_server_actions(cls, steps):
        """A Server Action step names a method its automation's records offer to automations."""
        from fullfinity.engine.automation_registry import automation_methods

        for step in steps:
            if step.step_type != "Server Action" or not step.server_action:
                continue
            await step.fetch_related("automation")
            model_name = await step.automation._target_model_name()
            if step.server_action not in automation_methods(model_name):
                raise ValidationError(t(
                    "'{method}' is not a callable automation method on {model}.",
                    method=step.server_action, model=model_label(get_model(model_name)),
                ))

    def _interval_timedelta(self):
        from datetime import timedelta
        n = self.interval_number
        unit = self.interval_unit or "Days"
        if unit == "Hours":
            return timedelta(hours=n)
        if unit == "Weeks":
            return timedelta(weeks=n)
        if unit == "Months":
            return timedelta(days=30 * n)
        return timedelta(days=n)

