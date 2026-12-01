# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Appraisal(Model):
    """One employee's review. action_start generates the participants (self +
    manager) and an answer per template item; participants fill via the wizard;
    action_done aggregates the score and feeds competency ratings to the matrix."""

    _verbose_name = "Appraisal"
    _track = True
    _order_by = ["appraisal_date DESC", "id DESC"]
    _collaborate = True
    _follow_fields = ["employee.work_contact", "manager.work_contact"]
    # A completed appraisal is the record of the review: its score was aggregated from the
    # manager's ratings and fed into the skills matrix, so changing it afterwards would leave
    # the two disagreeing. Goals agreed at the review are still added to it.
    _controlled_edits = [{
        "id": "appraisal_done",
        "condition": "Q(state='Done')",
        "exclusions": ["state", "goals"],
        "message": "This appraisal is complete and is kept as the record of the review. "
                   "Raise a new appraisal to review the employee again.",
    }]

    employee = ManyToOne(
        "Employee",
        related_name="appraisals",
        required=True,
        on_delete="CASCADE",
        description="Employee",
        searchable=True,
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
    appraisal_date = Date(default=lambda self: company_today(), description="Date")
    state = Selection(
        choices=["To Start", "Self-Assessment", "Manager Review", "Done"],
        default="To Start",
        description="Status",
    )
    overall_score = Float(default=0.0, description="Overall Score", hint="Average of the manager's ratings (0–5).")

    async def create(cls, records):
        # An appraisal raised under a campaign uses the campaign's template unless one was
        # chosen — a DEFAULT, so an explicit template stands.
        Campaign = get_model("AppraisalCampaign")
        for vals in records:
            if vals.get("template") or not vals.get("campaign"):
                continue
            campaign = vals["campaign"]
            campaign_id = campaign.id if isinstance(campaign, Model) else campaign
            found = await Campaign.filter(id=campaign_id).first()
            if found and found.template_id:
                vals["template"] = found.template_id
        return await super().create(records)

    async def get_display_name(self):
        # No name of its own — identify by employee and date.
        for record in self:
            await record.fetch_related("employee")
            emp = record.employee.name if record.employee else ""
            date_str = readable_date(record.appraisal_date) if record.appraisal_date else ""
            record.display_name = " - ".join(p for p in (emp, date_str) if p) or str(record.id)
    participants = OneToMany("AppraisalParticipant", related_name="appraisal", description="Participants")
    company = ManyToOne(
        "Company",
        related_name="appraisals",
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

    @Model.calculate("employee", "employee__manager", "state")
    async def compute_manager(self):
        for record in self:
            # Freeze the reviewing manager once the appraisal is underway. `action_start`
            # enrols the line manager (as of that moment) as the "Manager" participant, so
            # from Self-Assessment onward `manager` must stay that person — the reviewer of
            # record. Without this, a later change to the employee's line manager cascades
            # (inverse dependency on `employee.manager`) an elevated recompute that re-stores
            # `manager` on in-progress/Done appraisals, desyncing it from the actual
            # participant. While still "To Start" it tracks the current line manager.
            if record.state != "To Start" and record.manager_id:
                continue
            if record.employee:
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
        # Starting an appraisal creates participant rows the appraisal operator (hr_user) can
        # write but not create — trusted side-effect of the action; elevate the create.
        with elevate():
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
            nearest = min(levels, key=lambda lv: abs(lv.level_progress - target))
            existing = await EmployeeSkill.filter(
                employee=self.employee.id, skill_type=a.item.skill_type_id
            ).first()
            # Writing back appraised competencies to the employee's skills — hr_user is
            # read-only on EmployeeSkill; trusted side-effect of completing the appraisal.
            with elevate():
                if existing:
                    await EmployeeSkill.update([existing], skill_level=nearest.id)
                else:
                    await EmployeeSkill.create(
                        employee=self.employee.id,
                        skill_type=a.item.skill_type_id,
                        skill_level=nearest.id,
                    )

    async def report_data(self):
        """Structured review detail for the printed Performance Appraisal.

        The evaluation ratings/answers live two relations deep
        (appraisal -> participant -> answer -> item), beyond the report
        serializer's reach, so this hook assembles them: the template's items
        grouped into their sections with the self and manager rating/answer side
        by side, any additional (peer/upward) feedback honouring anonymity, and
        this appraisal's linked goals.
        """
        Answer = get_model("AppraisalAnswer")
        Goal = get_model("Goal")

        await self.fetch_related("participants", "template")
        await self.template.fetch_related("items")

        self_participant = None
        manager_participant = None
        other_participants = []
        for participant in (self.participants or []):
            if participant.role == "Self" and self_participant is None:
                self_participant = participant
            elif participant.role == "Manager" and manager_participant is None:
                manager_participant = participant
            else:
                other_participants.append(participant)

        async def answers_by_item(participant):
            if not participant:
                return {}
            answers = await Answer.filter(participant=participant.id).prefetch_related("item").all()
            return {a.item.id: a for a in answers if a.item}

        self_answers = await answers_by_item(self_participant)
        manager_answers = await answers_by_item(manager_participant)

        sections = []
        sections_by_name = {}
        for item in (self.template.items or []):
            await item.fetch_related("skill_type")
            competency = None
            if item.skill_type:
                await item.skill_type.get_display_name()
                competency = item.skill_type.display_name
            section_name = item.section or "General"
            if section_name not in sections_by_name:
                bucket = {"name": section_name, "items": []}
                sections_by_name[section_name] = bucket
                sections.append(bucket)
            is_rating = item.item_type in ("Rating", "Competency")
            self_answer = self_answers.get(item.id)
            manager_answer = manager_answers.get(item.id)
            sections_by_name[section_name]["items"].append(
                {
                    "title": item.title,
                    "item_type": item.item_type,
                    "is_rating": is_rating,
                    "competency": competency,
                    "self_rating": self_answer.rating if (self_answer and is_rating) else None,
                    "manager_rating": manager_answer.rating if (manager_answer and is_rating) else None,
                    "self_text": (self_answer.text_answer if (self_answer and not is_rating) else "") or "",
                    "manager_text": (manager_answer.text_answer if (manager_answer and not is_rating) else "") or "",
                }
            )

        additional_feedback = []
        for participant in other_participants:
            await participant.fetch_related("respondent")
            answers = await Answer.filter(participant=participant.id).prefetch_related("item").all()
            entries = []
            for answer in answers:
                if not answer.item:
                    continue
                if answer.item.item_type in ("Rating", "Competency") and answer.rating:
                    entries.append({"title": answer.item.title, "rating": answer.rating, "text": ""})
                elif answer.text_answer:
                    entries.append({"title": answer.item.title, "rating": None, "text": answer.text_answer})
            if not entries:
                continue
            respondent_name = "Anonymous"
            if not participant.is_anonymous and participant.respondent:
                await participant.respondent.get_display_name()
                respondent_name = participant.respondent.display_name
            additional_feedback.append(
                {
                    "role": participant.role,
                    "respondent": respondent_name,
                    "entries": entries,
                }
            )

        goals = await Goal.filter(appraisal=self.id).order_by("target_date ASC", "id DESC").all()
        goals_list = [
            {
                "name": goal.name,
                "description": goal.description or "",
                "target_date": goal.target_date,
                "progress": goal.progress or 0,
                "state": goal.state,
            }
            for goal in goals
        ]

        has_ratings = any(
            item["is_rating"] and (item["self_rating"] is not None or item["manager_rating"] is not None)
            for section in sections
            for item in section["items"]
        )

        return {
            "review_sections": sections,
            "additional_feedback": additional_feedback,
            "goals_list": goals_list,
            "has_self_participant": self_participant is not None,
            "has_manager_participant": manager_participant is not None,
            "has_review_items": any(section["items"] for section in sections),
            "has_ratings": has_ratings,
        }


class AppraisalParticipant(Model):
    """One respondent on an appraisal (self / manager / peer / upward), with the
    answers they give. Peer feedback can be anonymous to the subject."""

    _verbose_name = "Appraisal Participant"
    _name_field = "respondent"
    _order_by = ["id ASC"]
    # Submitted feedback is final — and for an anonymous respondent the link to the person
    # was severed on submission, so it must not be re-attached afterwards.
    _controlled_edits = [{
        "rows": True,
        "id": "participant_submitted",
        "condition": "Q(state='Submitted')",
        "exclusions": ["state"],
        "message": "This feedback has been submitted and can no longer be changed. "
                   "Invite another participant to collect more feedback.",
    }]

    appraisal = ManyToOne(
        "Appraisal",
        related_name="participants",
        required=True,
        on_delete="CASCADE",
        description="Appraisal",
    )
    # Nullable on purpose: an ANONYMOUS respondent's identity is severed the moment their
    # feedback becomes final (see AppraisalWizard._mark_submitted), leaving respondent NULL so
    # the answers that stay attached to this row can never be traced back to a person. It is
    # required at CREATE time (you invite a specific person — the form enforces it) and stays set
    # for non-anonymous roles and for anyone who hasn't submitted yet, which is how HR still
    # knows who owes feedback.
    respondent = ManyToOne(
        "Employee",
        related_name="appraisal_participations",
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
    # One row per template item, created at start; filled through action_fill's wizard.
    answers = OneToMany("AppraisalAnswer", related_name="participant", description="Answers", clone=True, readonly=True)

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
    _name_field = "item"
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
