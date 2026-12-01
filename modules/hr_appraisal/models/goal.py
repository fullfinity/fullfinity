# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Goal(Model):
    """An objective for an employee, optionally tied to an appraisal."""

    _verbose_name = "Goal"
    _track = True
    _order_by = ["target_date ASC", "id DESC"]
    _collaborate = True
    _follow_fields = ["employee.work_contact"]
    # A done or cancelled goal is settled. Its status stays editable on the ribbon, which is
    # how a goal is reopened.
    _controlled_edits = [{
        "id": "goal_closed",
        "condition": "Q(state__in=['Done', 'Cancelled'])",
        "exclusions": ["state"],
        "message": "This goal is closed. Set its status back to In Progress to change it.",
    }]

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
        # Follows the employee: an HR record belongs to the employee's company, not to
        # whoever happened to create it.
        calculate="compute_company",
        store=True,
        readonly=False,
        description="Company",
        required=True,
    )

    @Model.calculate("employee")
    async def compute_company(self):
        """The employee's company — see `Employee.assign_document_company`."""
        await get_model("Employee").assign_document_company(self)
