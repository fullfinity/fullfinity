from fullfinity.engine.base import *


class InterviewScorecard(Model):
    """One interviewer's structured evaluation of an applicant, filled against an
    EvaluationTemplate — the same shared primitive appraisals use. Submitting
    aggregates the ratings into a score that feeds the applicant's average."""

    _verbose_name = "Interview Scorecard"
    _order_by = ["id DESC"]

    applicant = ManyToOne(
        "Applicant",
        related_name="scorecards",
        required=True,
        on_delete="CASCADE",
        description="Applicant",
    )
    interviewer = ManyToOne(
        "Employee",
        related_name="interview_scorecards",
        on_delete="SET NULL",
        description="Interviewer",
    )
    template = ManyToOne(
        "EvaluationTemplate",
        related_name="scorecards",
        required=True,
        on_delete="RESTRICT",
        description="Template",
    )
    state = Selection(choices=["Pending", "Submitted"], default="Pending", description="Status")
    overall_score = Float(default=0.0, description="Score", hint="Average of the interviewer's ratings (0–5).")
    answers = OneToMany("InterviewScorecardAnswer", related_name="scorecard", description="Answers")
    company = ManyToOne(
        "Company",
        related_name="interview_scorecards",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    async def _submit(cls, record):
        """Aggregate ratings and mark Submitted."""
        Answer = get_model("InterviewScorecardAnswer")
        answers = await Answer.filter(scorecard=record.id).prefetch_related("item").all()
        ratings = [
            a.rating for a in answers
            if a.item and a.item.item_type in ("Rating", "Competency") and a.rating
        ]
        score = round(sum(ratings) / len(ratings), 2) if ratings else 0.0
        await cls.update([record], state="Submitted", overall_score=score)

    @Model.method
    async def action_fill(cls, records):
        """Open the guided wizard to score this interview, one item per screen."""
        record = records[0]
        await record.fetch_related("answers")
        answer_ids = [a.id for a in (record.answers or [])]
        if not answer_ids:
            raise UserError("There is nothing to score.")
        return {
            "type": "wizard",
            "model": "InterviewScorecardWizard",
            "title": "Interview Scorecard",
            "ctx": {"scorecard_id": record.id, "answer_ids": answer_ids},
        }


class InterviewScorecardAnswer(Model):
    """One interviewer's answer to one evaluation item: a 0–5 rating or free text."""

    _verbose_name = "Scorecard Answer"
    _order_by = ["id ASC"]

    scorecard = ManyToOne(
        "InterviewScorecard",
        related_name="answers",
        required=True,
        on_delete="CASCADE",
        description="Scorecard",
    )
    item = ManyToOne(
        "EvaluationTemplateItem",
        related_name="scorecard_answers",
        required=True,
        on_delete="CASCADE",
        description="Item",
    )
    rating = Integer(default=0, description="Rating", hint="0–5.")
    text_answer = Text(description="Answer")
