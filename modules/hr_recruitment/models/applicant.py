from fullfinity.engine.base import *


class Applicant(Model):
    """A candidate for a job position, moving through the recruitment stages.
    Interviews are scheduled as Meetings; hiring creates the linked Employee."""

    _verbose_name = "Applicant"
    _track = True
    _order_by = ["id DESC"]

    name = Char(max_length=255, required=True, description="Applicant Name")
    applicant_ref = Char(max_length=64, readonly=True, index=True, description="Reference")
    job_position = ManyToOne(
        "JobPosition",
        related_name="applicants",
        on_delete="SET NULL",
        description="Job Position",
    )
    stage = ManyToOne(
        "RecruitmentStage",
        related_name="applicants",
        on_delete="RESTRICT",
        description="Stage",
    )
    email = Char(max_length=255, description="Email")
    phone = Char(max_length=150, description="Phone")
    cv = File(description="CV / Resume")
    source = Selection(
        choices=["Website", "Referral", "Agency", "LinkedIn", "Other"],
        default="Website",
        description="Source",
    )
    expected_salary = Monetary(default=0.0, currency_field="currency", description="Expected Salary")
    currency = ManyToOne("Currency", related_name="applicants", on_delete="RESTRICT", description="Currency")
    availability = Char(max_length=255, description="Availability", hint="Notice period or earliest start.")
    rating = Integer(default=0, description="Evaluation", hint="Overall rating, 0–5.")
    scorecards = OneToMany("InterviewScorecard", related_name="applicant", description="Interview Scorecards")
    avg_score = Float(
        default=0.0,
        store=True,
        calculate="compute_avg_score",
        description="Avg Interview Score",
    )
    recruiter = ManyToOne(
        "Employee",
        related_name="recruiting_applicants",
        on_delete="SET NULL",
        description="Recruiter",
    )
    linked_employee = ManyToOne(
        "Employee",
        related_name="from_applicant",
        on_delete="SET NULL",
        description="Hired Employee",
    )
    company = ManyToOne(
        "Company",
        related_name="applicants",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    async def create(cls, records):
        Sequence = get_model("Sequence")
        Stage = get_model("RecruitmentStage")
        default_stage = None
        for record in records:
            if not record.get("applicant_ref"):
                record["applicant_ref"] = await Sequence.get_next("hr_applicant_sequence")
            if not record.get("stage"):
                if default_stage is None:
                    default_stage = await Stage.filter(active=True).order_by("sequence ASC").first()
                if default_stage:
                    record["stage"] = default_stage.id
        return await super().create(records)

    @Model.calculate("scorecards", "scorecards__overall_score", "scorecards__state")
    async def compute_avg_score(self):
        for record in self:
            await record.fetch_related("scorecards")
            scores = [s.overall_score for s in (record.scorecards or []) if s.state == "Submitted"]
            record.avg_score = round(sum(scores) / len(scores), 2) if scores else 0.0

    @Model.method
    async def action_request_scorecards(cls, records):
        """Create a Pending scorecard (with a blank answer per template item) for each
        of the position's interviewers, using the position's interview template."""
        Scorecard = get_model("InterviewScorecard")
        Answer = get_model("InterviewScorecardAnswer")
        for app in records:
            await app.fetch_related("job_position")
            job = app.job_position
            if not job:
                raise UserError("Set a job position before requesting scorecards.")
            await job.fetch_related("interviewers", "interview_template")
            template = job.interview_template
            if not template:
                raise UserError("Set an interview scorecard template on the job position.")
            await template.fetch_related("items")
            for emp in (job.interviewers or []):
                existing = await Scorecard.filter(applicant=app.id, interviewer=emp.id).first()
                if existing:
                    continue
                sc = await Scorecard.create(
                    applicant=app.id, interviewer=emp.id, template=template.id, company=app.company_id
                )
                for item in (template.items or []):
                    await Answer.create(scorecard=sc.id, item=item.id)

    @Model.method
    async def action_schedule_interview(cls, records):
        """Create an interview Meeting with the position's interviewers as attendees."""
        Meeting = get_model("Meeting")
        for app in records:
            await app.fetch_related("job_position")
            attendee_cmds = []
            if app.job_position:
                await app.job_position.fetch_related("interviewers")
                for emp in (app.job_position.interviewers or []):
                    await emp.fetch_related("work_contact")
                    if emp.work_contact:
                        attendee_cmds.append(["L", emp.work_contact.id])
            await Meeting.create(
                name=f"Interview: {app.name}",
                attendees=attendee_cmds,
            )

    @Model.method
    async def action_create_employee(cls, records):
        """Hire the applicant: create the Employee, link it, and move to the won stage."""
        Employee = get_model("Employee")
        Stage = get_model("RecruitmentStage")
        won = await Stage.filter(is_won=True).order_by("sequence ASC").first()
        for app in records:
            if app.linked_employee_id:
                raise UserError("This applicant is already linked to an employee.")
            await app.fetch_related("job_position")
            emp = await Employee.create(
                name=app.name,
                work_email=app.email,
                job_position=app.job_position_id,
                company=app.company_id,
            )
            vals = {"linked_employee": emp.id}
            if won:
                vals["stage"] = won.id
            await cls.update([app], **vals)
