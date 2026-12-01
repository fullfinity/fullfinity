# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from datetime import timedelta


# Who a step's activity is assigned to when the plan is launched on a lead.
ASSIGN_SALESPERSON = "Salesperson"
ASSIGN_LAUNCHING_USER = "Launching User"
ASSIGN_SPECIFIC_USER = "Specific User"


class ActivityPlan(Model):
    """A reusable sequence of activities (a cadence) launched on leads in one go.

    Launching the plan on a lead schedules one Activity per step, each due its step's
    `delay_days` after the chosen start date and assigned by the step's own rule — so
    "call on day 0, send the proposal on day 3, chase on day 10" is set up once and
    scheduled with one click instead of three hand-built activities per lead.
    """

    _verbose_name = "Activity Plan"
    _order_by = ["name ASC"]

    name = Char(max_length=200, required=True, description="Plan Name")
    description = Text(description="Purpose", hint="When this plan is meant to be used.")
    active = Boolean(default=True, description="Active")
    lines = OneToMany(
        "ActivityPlanLine",
        related_name="plan",
        description="Steps",
        clone=True,
    )
    step_count = Integer(
        default=0,
        description="Steps",
        aggregate=Count("lines"),
        store=False,
    )


class ActivityPlanLine(Model):
    """One step of an ActivityPlan: what to do, how many days in, and who does it."""

    _verbose_name = "Activity Plan Step"
    _name_field = "summary"
    _order_by = ["sequence ASC", "id ASC"]

    plan = ManyToOne(
        "ActivityPlan",
        related_name="lines",
        required=True,
        description="Plan",
        on_delete="CASCADE",
    )
    sequence = Integer(default=10, description="Sequence")
    activity_type = ManyToOne(
        "ActivityType",
        related_name="activity_plan_lines",
        required=True,
        description="Activity Type",
        on_delete="RESTRICT",
    )
    summary = Char(
        max_length=200,
        description="Summary",
        hint="The activity's title. Leave blank to use the activity type's name.",
    )
    note = Text(description="Notes", hint="Copied onto the scheduled activity.")
    # The activity type's usual lead time unless somebody sets the step's own (compute_delay_days).
    delay_days = Integer(
        description="Due In (Days)",
        hint="Days after the plan's start date that this activity is due.",
        calculate="compute_delay_days",
        store=True,
        readonly=False,
    )
    assign_to = Selection(
        choices=[ASSIGN_SALESPERSON, ASSIGN_LAUNCHING_USER, ASSIGN_SPECIFIC_USER],
        default=ASSIGN_SALESPERSON,
        required=True,
        description="Assign To",
        hint="Salesperson: the lead's salesperson, or whoever launches the plan when the "
        "lead has none. Launching User: whoever launches the plan. Specific User: the "
        "person named on the step.",
    )
    user = ManyToOne(
        "User",
        related_name="activity_plan_lines",
        description="Assignee",
        on_delete="RESTRICT",
        filter="Q(groups__identifier='core_internal')",
    )

    @Model.validate("assign_to", "user")
    async def validate_assignee(self):
        if self.assign_to == ASSIGN_SPECIFIC_USER and not self.user_id:
            raise ValidationError(t("Choose the person this step is assigned to."))

    @Model.validate("delay_days")
    async def validate_delay(self):
        if self.delay_days < 0:
            raise ValidationError(
                t("A step cannot fall due before the plan starts. Use 0 for the start date itself.")
            )

    @Model.calculate("activity_type")
    async def compute_delay_days(self):
        """A step's type proposes its own usual lead time as the step's offset — however
        the step is created; a number somebody gives stands."""
        await self.fetch_related("activity_type")
        for line in self:
            line.delay_days = (
                line.activity_type.default_scheduled_date if line.activity_type else line.delay_days
            )

    def _due_date(self, start):
        """The day this step falls due when the plan starts on `start`."""
        return start + timedelta(days=self.delay_days)

    def _assignee_for(self, lead_user, launching_user):
        """The user this step's activity goes to, for one lead.

        Reads only fields already loaded (`user` is fetched by the caller), so it costs
        no query per step.
        """
        if self.assign_to == ASSIGN_SPECIFIC_USER:
            return self.user
        if self.assign_to == ASSIGN_LAUNCHING_USER:
            return launching_user
        return lead_user or launching_user


class ActivityPlanLaunchWizard(Model):
    """Pick a plan and a start date, then schedule its steps on the selected leads."""

    _transient = True
    _verbose_name = "Launch Activity Plan"

    plan = ManyToOne(
        "ActivityPlan",
        related_name="launch_wizards",
        required=True,
        description="Plan",
        on_delete="CASCADE",
    )
    start_date = Date(
        required=True,
        description="Start Date",
        hint="Each step falls due its number of days after this date.",
        default=lambda self: company_today(),
    )

    async def action_launch(self):
        active_ids = self.ctx.get("active_ids") or []
        if not active_ids:
            raise UserError(t("Select at least one lead to launch the plan on."))
        CrmLead = get_model("CrmLead")
        leads = await CrmLead.filter(id__in=active_ids).all()
        if not leads:
            raise UserError(t("Select at least one lead to launch the plan on."))
        created = await CrmLead.apply_activity_plan(leads, self.plan, start_date=self.start_date)
        return {
            "type": "close",
            "reload": True,
            "notify": t_plural(
                "Scheduled {count} activity.", "Scheduled {count} activities.", count=len(created)
            ),
        }

