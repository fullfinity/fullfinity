# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EmployeeRecruitmentLink(Model):
    """The employee form's Application button: the applicant record this employee was hired
    from."""

    __inherit__ = "Employee"

    from_applicant = OneToMany("Applicant", related_name="linked_employee", description="Application")
    applicant_count = Integer(
        default=0,
        store=False,
        aggregate=Count("from_applicant"),
        description="Application",
    )

    async def action_view_application(self):
        """Open the application this employee was hired from."""
        applicants = await get_model("Applicant").filter(linked_employee=self.id).all()
        if len(applicants) == 1:
            return await get_action(model="Applicant", record_id=applicants[0].id)
        return await get_action(
            identifier="hr_applicant_action",
            global_filter=f"Q(linked_employee__id={self.id})",
        )
