from fullfinity.engine.base import *


class JobPositionRecruitment(Model):
    """Extends JobPosition with recruitment data — whether it's published, who
    recruits/interviews for it, and its applicant pipeline."""

    __inherit__ = "JobPosition"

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
        calculate="compute_applicant_count",
        store=False,
        description="Applicants",
    )

    @Model.calculate("applicants")
    async def compute_applicant_count(self):
        for record in self:
            await record.fetch_related("applicants")
            record.applicant_count = len(record.applicants or [])


class FkJobPositionInterviewer(Model):
    """M2M join: JobPosition ↔ Employee (interviewers)."""

    _verbose_name = "Job Position Interviewer"

    job_position = ManyToOne("JobPosition", related_name="interviewer_relations", on_delete="CASCADE", description="Job Position")
    employee = ManyToOne("Employee", related_name="interviewer_position_relations", on_delete="CASCADE", description="Interviewer")
