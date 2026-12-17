# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Applicant(Model):
    """A candidate for a job position, moving through the recruitment stages.
    Interviews are scheduled as Meetings; hiring creates the linked Employee."""

    _verbose_name = "Applicant"
    # Unique within the COMPANY, matching how it is numbered: each company
    # counts its own, so two may hold the same reference.
    _unique_together = [("company", "applicant_ref")]
    # Numbered from the documents that exist, not a stored counter — see
    # `_numbering`. Scope and period are stated rather than assumed.
    _numbering = {
        "applicant_ref": {
            "when": "create",
            "sequence": "hr_applicant_sequence",
            "date": None,
        },
    }
    _track = True
    _order_by = ["sequence ASC", "id DESC"]
    # Records read as "APP-2026-00014 - Marisol Vega" everywhere (breadcrumb, pickers,
    # messages), so the reference travels with the name instead of being a field the
    # form has to show. Stored so name_search matches on either half.
    _name_field = "display_label"
    _collaborate = True
    _follow_fields = ["recruiter.work_contact"]

    # Where the card sits in its lane. The board writes it on drop (the resequence
    # endpoint renumbers the lane 1..N in the order it shows), so a dropped card stays where
    # it was put instead of snapping back to creation order on the next read. A new record's
    # 0 sorts above every placed one: what was just created is at the top until someone
    # moves it. Not tracked: a drop renumbers every card below it, and twenty "Position
    # changed" lines in twenty change logs would record one gesture as twenty events.
    sequence = Integer(default=0, description="Position", readonly=True, track=False)

    name = Char(max_length=255, required=True, description="Applicant Name")
    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The number is assigned in create(), so the
    # "Draft" placeholder is never what lands in the column.
    applicant_ref = Char(max_length=64, readonly=True, index=True, description="Reference")
    display_label = Char(
        max_length=400,
        store=True,
        calculate="compute_display_label",
        description="Applicant",
    )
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
        default=lambda self: self._default_stage(),
    )
    image = File(description="Photo")
    email = Char(max_length=255, description="Email")
    phone = Char(max_length=150, phone=True, description="Phone")
    cv = File(description="CV / Resume")
    source = Selection(
        choices=["Website", "Referral", "Agency", "LinkedIn", "Other"],
        default="Website",
        description="Source",
    )
    expected_salary = Monetary(default=0.0, currency_field="currency", description="Expected Salary")
    # Defaults to the company's own base currency — the amounts on this record are
    # held in it, and a blank leaves every Monetary here with no currency to render
    # or convert against. A caller that means another currency simply passes one.
    currency = ManyToOne(
        "Currency",
        related_name="applicants",
        on_delete="RESTRICT",
        description="Currency",
        default=lambda self: get_user_company_currency(self),
    )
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
        required=True,
    )

    async def _default_stage(self):
        """First active recruitment stage — resolved at form-open so a new applicant
        shows its stage immediately rather than blank-until-save."""
        stage = await get_model("RecruitmentStage").filter(active=True).order_by("sequence ASC").first()
        return stage.id if stage else None

    # `create` is not overridden: its only job was numbering, which the model
    # now declares in `_numbering` and the engine fills.

    async def create_from_email(cls, sender_email=None, subject=None, body=None,
                                attachments=None, route=None):
        """An application sent by email to a job position's alias. Called by `EmailRoute`.

        The standard route names the record after the SUBJECT — "Application for Sales
        Manager" is not a person. An applicant is the SENDER: named from their contact when one
        is known, else their address, with the email (and the CV attached to it) filed on the
        applicant for the recruiter to read. The job position comes from the route.
        """
        EmailRoute = get_model("EmailRoute")
        contact = await EmailRoute.sender_contact(sender_email) if sender_email else None
        known_name = contact.name if contact and contact.name and contact.name != sender_email else None
        vals = dict(route.defaults or {}) if route else {}
        vals["name"] = known_name or sender_email or subject or t("Applicant")
        if sender_email:
            vals["email"] = sender_email
        if route and route.company_id:
            vals.setdefault("company", route.company_id)
        record = (await cls.create(**vals))[0]
        await EmailRoute.file_email("Applicant", record.id, sender_email, subject, body, attachments)
        return record

    @Model.calculate("applicant_ref", "name")
    async def compute_display_label(self):
        """"<ref> - <name>", or just the name until the reference is assigned (the
        sequence lands at create, so an unsaved record still reads sensibly)."""
        for record in self:
            record.display_label = " - ".join(p for p in (record.applicant_ref, record.name) if p) or ""

    @Model.calculate("scorecards", "scorecards__overall_score", "scorecards__state")
    async def compute_avg_score(self):
        for record in self:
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
        """Create the interview Meeting — the position's interviewers invited, the candidate's
        details in its description — and OPEN it, so the recruiter sets the time and place.

        It used to create the meeting and return nothing: the click did nothing anyone could
        see, the meeting sat at a default time in nobody's view, and a second click made a
        second one."""
        Meeting = get_model("Meeting")
        meetings = []
        for app in records:
            await app.fetch_related("job_position")
            attendee_ids = []
            if app.job_position:
                await app.job_position.fetch_related("interviewers")
                for emp in (app.job_position.interviewers or []):
                    await emp.fetch_related("work_contact")
                    if emp.work_contact:
                        attendee_ids.append(emp.work_contact.id)
            details = [app.display_label or app.name]
            if app.job_position:
                details.append(t("Position: {position}", position=app.job_position.name))
            if app.email:
                details.append(t("Email: {email}", email=app.email))
            if app.phone:
                details.append(t("Phone: {phone}", phone=app.phone))
            # Scheduling the interview creates a Meeting — the recruitment role has no create
            # on Meeting (owned by the meetings module); trusted side-effect of the action.
            with elevate():
                meeting = await Meeting.create(
                    name=t("Interview: {name}", name=app.name),
                    description="\n".join(details),
                    attendees=[["link", attendee_ids]] if attendee_ids else [],
                )
            meetings.append(meeting[0])
        if len(meetings) == 1:
            return await get_action(model="Meeting", record_id=meetings[0].id)
        return {
            "type": "notify",
            "color": "green",
            "message": t_plural(
                "Scheduled {count} interview.", "Scheduled {count} interviews.",
                count=len(meetings),
            ),
        }

    @Model.method
    async def action_create_employee(cls, records):
        """Hire the applicant: create the Employee (in the position's department), link it,
        move the applicant to the hired stage, and open the new employee record to finish
        it — it used to be created in silence, with no department, and nothing opened."""
        Employee = get_model("Employee")
        Stage = get_model("RecruitmentStage")
        won = await Stage.filter(is_won=True).order_by("sequence ASC").first()
        hired = []
        for app in records:
            if app.linked_employee_id:
                raise UserError("This applicant is already linked to an employee.")
            await app.fetch_related("job_position")
            emp = await Employee.create(
                name=app.name,
                work_email=app.email,
                job_position=app.job_position_id,
                department=app.job_position.department_id if app.job_position else None,
                company=app.company_id,
            )
            vals = {"linked_employee": emp.id}
            if won:
                vals["stage"] = won.id
            await cls.update([app], **vals)
            hired.append(emp[0])
        if len(hired) == 1:
            return await get_action(model="Employee", record_id=hired[0].id)
        return {
            "type": "notify",
            "color": "green",
            "message": t_plural(
                "Hired {count} applicant.", "Hired {count} applicants.", count=len(hired),
            ),
        }
