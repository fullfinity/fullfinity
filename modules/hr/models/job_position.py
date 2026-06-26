from fullfinity.engine.base import *


class JobPosition(Model):
    """A role within a department. Promotes Contact's free-text ``job_position``
    Char to a real model; ``is_published`` and the recruitment fields are extended
    by ``hr_recruitment`` (this base module only declares the role itself)."""

    _verbose_name = "Job Position"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Job Title")
    active = Boolean(default=True, description="Active")
    department = ManyToOne(
        "Department",
        related_name="job_positions",
        on_delete="SET NULL",
        description="Department",
    )
    description = Text(description="Job Description")
    requirements = Text(description="Requirements")
    expected_count = Integer(default=1, description="Target Headcount")
    employees = OneToMany("Employee", related_name="job_position", description="Employees")
    employee_count = Integer(
        calculate="compute_employee_count",
        store=False,
        description="Current Headcount",
    )
    company = ManyToOne(
        "Company",
        related_name="job_positions",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    @Model.calculate("employees")
    async def compute_employee_count(self):
        for record in self:
            await record.fetch_related("employees")
            record.employee_count = len(record.employees or [])
