# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class JobPositionRecruitment(Model):
    """Extends JobPosition with recruitment data — whether it's published, who
    recruits/interviews for it, and its applicant pipeline."""

    __inherit__ = "JobPosition"

    # Declared here rather than on the base, with the field it names — a follow path may
    # only reference relations the declaring module can guarantee exist. The engine unions
    # this onto whatever the base declares.
    _follow_fields = ["recruiter.work_contact"]

    is_published = Boolean(default=False, description="Published", hint="Show on the careers page.")
    recruiter = ManyToOne(
        "Employee",
        related_name="recruiting_positions",
        on_delete="SET NULL",
        description="Recruiter",
    )
    interviewers = ManyToMany(
        "Employee",
        related_name="interview_positions",
        through="FkJobPositionInterviewer",
        description="Interviewers",
    )
    interview_template = ManyToOne(
        "EvaluationTemplate",
        related_name="job_positions",
        on_delete="SET NULL",
        description="Interview Scorecard",
        hint="Template interviewers fill to score applicants for this position.",
    )
    applicants = OneToMany("Applicant", related_name="job_position", description="Applicants")
    applicant_count = Integer(
        aggregate=Count("applicants"),
        store=False,
        description="Applicants",
    )
    email_alias = Char(
        max_length=100,
        description="Email Alias",
        hint="Email to it becomes an applicant for this position, the CV attached. 'careers' takes "
        "careers@ any domain your mailboxes receive; write a full address (careers@acme.com) when "
        "several companies share one mailbox.",
    )
    # The EmailRoute kept in sync with email_alias (EmailRoute.sync_alias).
    email_route = ManyToOne(
        "EmailRoute",
        related_name="job_positions",
        description="Email Route",
        on_delete="SET NULL",
    )

    async def create(cls, records):
        result = await super().create(records)
        for owner in result:
            if owner.email_alias:
                await owner._sync_job_position_alias()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "email_alias" in vals:
            for owner in records:
                await owner._sync_job_position_alias()
        return result

    async def _sync_job_position_alias(self):
        """Mail to the alias creates an applicant for this position, read from the email itself (EmailRoute.sync_alias)."""
        await get_model("EmailRoute").sync_alias(self, "Applicant", {"job_position": self.id}, read_attachments=True)


    async def action_view_applicants(self):
        """View all applicants for this job position."""
        return await get_action(
            identifier="hr_applicant_action",
            global_filter=f"Q(job_position__eq={self.id})",
        )


class FkJobPositionInterviewer(Model):
    """M2M join: JobPosition ↔ Employee (interviewers)."""

    _verbose_name = "Job Position Interviewer"

    job_position = ManyToOne("JobPosition", related_name="interviewer_relations", on_delete="CASCADE", description="Job Position")
    employee = ManyToOne("Employee", related_name="interviewer_position_relations", on_delete="CASCADE", description="Interviewer")
