from fullfinity.engine.base import *
from datetime import date


class Appraisal(Model):
    """One employee's review. action_start generates the participants (self +
    manager) and an answer per template item; participants fill via the wizard;
    action_done aggregates the score and feeds competency ratings to the matrix."""

    _verbose_name = "Appraisal"
    _track = True
    _order_by = ["appraisal_date DESC", "id DESC"]

    employee = ManyToOne(
        "Employee",
        related_name="appraisals",
        required=True,
        on_delete="CASCADE",
        description="Employee",
    )
    campaign = ManyToOne(
        "AppraisalCampaign",
        related_name="appraisals",
        on_delete="SET NULL",
        description="Campaign",
    )
    template = ManyToOne(
        "EvaluationTemplate",
        related_name="appraisals",
        required=True,
        on_delete="RESTRICT",
        description="Evaluation Template",
    )
    manager = ManyToOne(
        "Employee",
        related_name="appraisals_to_review",
        on_delete="SET NULL",
        store=True,
        calculate="compute_manager",
        description="Manager",
    )
    appraisal_date = Date(default=lambda self: date.today(), description="Date")
    state = Selection(
        choices=["To Start", "Self-Assessment", "Manager Review", "Done"],
        default="To Start",
        description="Status",
    )
    overall_score = Float(default=0.0, description="Overall Score", hint="Average of the manager's ratings (0–5).")
    participants = OneToMany("AppraisalParticipant", related_name="appraisal", description="Participants")
    company = ManyToOne(
        "Company",
        related_name="appraisals",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    @Model.calculate("employee", "employee__manager")
    async def compute_manager(self):
        for record in self:
            await record.fetch_related("employee")
            if record.employee:
                await record.employee.fetch_related("manager")
                record.manager = record.employee.manager
            else:
                record.manager = None

    async def _add_participant(self, respondent, role, is_anonymous=False):
        """Create a participant and a blank answer for each template item."""
        Participant = get_model("AppraisalParticipant")
        Answer = get_model("AppraisalAnswer")
        if not respondent:
            return None
        respondent_id = respondent.id if hasattr(respondent, "id") else respondent
        participant = await Participant.create(
            appraisal=self.id, respondent=respondent_id, role=role, is_anonymous=is_anonymous
        )
        await self.fetch_related("template")
        await self.template.fetch_related("items")
        for item in (self.template.items or []):
            await Answer.create(participant=participant.id, item=item.id)
        return participant

    @Model.method
    async def action_start(cls, records):
        for record in records:
            if record.state != "To Start":
                raise UserError("This appraisal has already started.")
            await record.fetch_related("employee", "participants")
            if record.participants:
                raise UserError("Participants already exist for this appraisal.")
            # Self-assessment + the line manager's review.
            await record._add_participant(record.employee, "Self")
            await record.employee.fetch_related("manager")
            if record.employee.manager:
                await record._add_participant(record.employee.manager, "Manager")
            await cls.update([record], state="Self-Assessment")

    @Model.method
    async def action_manager_review(cls, records):
        for record in records:
            if record.state != "Self-Assessment":
                raise UserError("Move to Manager Review only from Self-Assessment.")
            await cls.update([record], state="Manager Review")

    @Model.method
    async def action_done(cls, records):
        for record in records:
            if record.state != "Manager Review":
                raise UserError("An appraisal is completed from Manager Review.")
            score = await record._aggregate_manager_score()
            await record._writeback_competencies()
            await cls.update([record], state="Done", overall_score=score)

    async def _manager_participant(self):
        await self.fetch_related("participants")
        for p in (self.participants or []):
            if p.role == "Manager":
                return p
        return None

    async def _aggregate_manager_score(self):
        """Overall score = average of the manager's numeric ratings."""
        mgr = await self._manager_participant()
        if not mgr:
            return 0.0
        Answer = get_model("AppraisalAnswer")
        answers = await Answer.filter(participant=mgr.id).prefetch_related("item").all()
        ratings = [
            a.rating
            for a in answers
            if a.item and a.item.item_type in ("Rating", "Competency") and a.rating
        ]
        return round(sum(ratings) / len(ratings), 2) if ratings else 0.0

    async def _writeback_competencies(self):
        """Feed the manager's competency ratings into the employee's skills matrix:
        upsert the EmployeeSkill at the SkillLevel whose progress is nearest the
        rating (0–5 → 0–100%)."""
        mgr = await self._manager_participant()
        if not mgr:
            return
        Answer = get_model("AppraisalAnswer")
        EmployeeSkill = get_model("EmployeeSkill")
        SkillLevel = get_model("SkillLevel")
        await self.fetch_related("employee")
        answers = await Answer.filter(participant=mgr.id).prefetch_related("item").all()
        for a in answers:
            if not (a.item and a.item.item_type == "Competency" and a.rating and a.item.skill_type_id):
                continue
            levels = await SkillLevel.filter(skill_type=a.item.skill_type_id).all()
            if not levels:
                continue
            target = (a.rating / 5.0) * 100.0
            nearest = min(levels, key=lambda lv: abs((lv.level_progress or 0) - target))
            existing = await EmployeeSkill.filter(
                employee=self.employee.id, skill_type=a.item.skill_type_id
            ).first()
            if existing:
                await EmployeeSkill.update([existing], skill_level=nearest.id)
            else:
                await EmployeeSkill.create(
                    employee=self.employee.id,
                    skill_type=a.item.skill_type_id,
                    skill_level=nearest.id,
                )


class AppraisalParticipant(Model):
    """One respondent on an appraisal (self / manager / peer / upward), with the
    answers they give. Peer feedback can be anonymous to the subject."""

    _verbose_name = "Appraisal Participant"
    _order_by = ["id ASC"]

    appraisal = ManyToOne(
        "Appraisal",
        related_name="participants",
        required=True,
        on_delete="CASCADE",
        description="Appraisal",
    )
    respondent = ManyToOne(
        "Employee",
        related_name="appraisal_participations",
        required=True,
        on_delete="CASCADE",
        description="Respondent",
    )
    role = Selection(
        choices=["Self", "Manager", "Peer", "Upward"],
        default="Peer",
        description="Role",
    )
    is_anonymous = Boolean(default=False, description="Anonymous", hint="Hide this respondent's identity from the subject.")
    state = Selection(choices=["Invited", "Submitted"], default="Invited", description="Status")
    answers = OneToMany("AppraisalAnswer", related_name="participant", description="Answers")

    @Model.method
    async def action_fill(cls, records):
        """Open the guided wizard to fill this participant's answers, one per screen."""
        record = records[0]
        await record.fetch_related("answers")
        answer_ids = [a.id for a in (record.answers or [])]
        if not answer_ids:
            raise UserError("There is nothing to fill in.")
        return {
            "type": "wizard",
            "model": "AppraisalWizard",
            "title": "Evaluation",
            "ctx": {"participant_id": record.id, "answer_ids": answer_ids},
        }


class AppraisalAnswer(Model):
    """One participant's answer to one evaluation item: a 0–5 rating (Rating /
    Competency items) or free text (Text items)."""

    _verbose_name = "Appraisal Answer"
    _order_by = ["id ASC"]

    participant = ManyToOne(
        "AppraisalParticipant",
        related_name="answers",
        required=True,
        on_delete="CASCADE",
        description="Participant",
    )
    item = ManyToOne(
        "EvaluationTemplateItem",
        related_name="answers",
        required=True,
        on_delete="CASCADE",
        description="Item",
    )
    rating = Integer(default=0, description="Rating", hint="0–5.")
    text_answer = Text(description="Answer")
