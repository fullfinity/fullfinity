from datetime import date

from fullfinity.engine.base import *


class ProjectTimesheet(Model):
    """A unit of time logged by a user against a project task.

    Timesheets are the source of truth for a task's actual effort (the task's
    `actual_hours` rolls up from them). Billing (turning billable timesheets into
    invoice lines) lives in the `project_invoicing` bridge, so base projects can
    track time without depending on invoicing.
    """

    _verbose_name = "Timesheet"
    _order_by = ["date DESC", "id DESC"]
    _track = True

    task = ManyToOne(
        "ProjectTask",
        related_name="timesheets",
        required=True,
        description="Task",
        on_delete="CASCADE",
    )
    # Denormalized from the task for grouping/reporting; auto-derived.
    project = ManyToOne(
        "Project",
        related_name="timesheets",
        description="Project",
        related_field="task__project",
        on_delete="CASCADE",
    )
    user = ManyToOne(
        "User",
        related_name="timesheets",
        description="User",
        default=lambda self: get_current_user(self),
        on_delete="SET NULL",
    )
    date = Date(
        required=True,
        default=lambda self: date.today(),
        description="Date",
    )
    hours = Float(default=0.0, required=True, description="Hours")
    description = Char(max_length=255, description="Description")

    @Model.validate("hours")
    def validate_hours(self):
        if self.hours is not None and self.hours < 0:
            raise ValidationError("Logged hours cannot be negative.")
