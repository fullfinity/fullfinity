from fullfinity.engine.base import *


class Goal(Model):
    """An objective for an employee, optionally tied to an appraisal."""

    _verbose_name = "Goal"
    _track = True
    _order_by = ["target_date ASC", "id DESC"]

    name = Char(max_length=255, required=True, description="Goal")
    employee = ManyToOne(
        "Employee",
        related_name="goals",
        required=True,
        on_delete="CASCADE",
        description="Employee",
    )
    appraisal = ManyToOne(
        "Appraisal",
        related_name="goals",
        on_delete="SET NULL",
        description="Appraisal",
    )
    description = Text(description="Description")
    target_date = Date(description="Target Date")
    progress = Integer(default=0, description="Progress (%)", hint="0–100.")
    state = Selection(
        choices=["Draft", "In Progress", "Done", "Cancelled"],
        default="Draft",
        description="Status",
    )
    company = ManyToOne(
        "Company",
        related_name="goals",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
