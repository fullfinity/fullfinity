# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class JobPosition(Model):
    """A role within a department. Promotes Contact's free-text ``job_position``
    Char to a real model; ``is_published`` and the recruitment fields are extended
    by ``hr_recruitment`` (this base module only declares the role itself)."""

    _verbose_name = "Job Position"
    _order_by = ["name ASC"]
    _track = True
    _collaborate = True
    # No `_follow_fields` here: the only person to auto-subscribe is the recruiter, and
    # `recruiter` is a field `hr_recruitment` adds. Naming it from this module made a base
    # `hr` install fail validation outright ("segment 'recruiter' is not a relational field
    # on JobPosition"), because the path is resolved against whatever is composed — which,
    # without the add-on, is a JobPosition that has no recruiter. The subscription is
    # declared beside the field, on `JobPositionRecruitment`; the engine unions each
    # fragment's list onto the base, so it takes effect exactly when the field exists.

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
        aggregate=Count("employees"),
        store=False,
        description="Current Headcount",
    )
    company = ManyToOne(
        "Company",
        related_name="job_positions",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
        required=True,
    )
