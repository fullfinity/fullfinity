from fullfinity.engine.base import *


class ActivityPlan(Model):
    """A reusable template of activities (a cadence) that can be applied to a lead.

    Applying the plan creates one Activity per line, with each due `delay_days`
    from the day it is applied.
    """

    _verbose_name = "Activity Plan"
    _order_by = ["name ASC"]

    name = Char(max_length=200, required=True, description="Plan Name")
    active = Boolean(default=True, description="Active")
    lines = OneToMany(
        "ActivityPlanLine",
        related_name="plan",
        description="Activities",
    )


class ActivityPlanLine(Model):
    """One planned activity within an ActivityPlan."""

    _verbose_name = "Activity Plan Step"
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
    summary = Char(max_length=200, description="Summary")
    delay_days = Integer(
        default=0,
        description="Due In (days)",
        hint="Days after the plan is applied that this activity is due.",
    )
