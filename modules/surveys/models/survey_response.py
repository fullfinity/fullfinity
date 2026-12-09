# SPDX-License-Identifier: Apache-2.0
import base64
from datetime import timedelta

from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized

from ._constants import RESPONSE_STATES, SITTING_GRACE_SECONDS


class SurveyResponse(Model):
    """One submission (attempt) at a survey.

    Anonymity is explicit and load-bearing: for an "Anyone with the link" survey
    the ``respondent``/``email``/``ip_address`` are deliberately left null (see
    ``Survey.record_response``) — only what a question asks is stored. An invited
    or logged-in response is intentionally tied to a person.
    """

    _verbose_name = "Survey Response"
    _name_field = "email"
    _order_by = ["created_date DESC"]
    _composite_indexes = [["survey", "state"]]
    # A completed response is what the respondent submitted and what grading made of it:
    # who answered, the score, whether it passed. Editing it afterwards would forge a result
    # (a certification passed on paper). The certificate is rendered onto it AFTER completion,
    # so it stays writable; links a bridge stamps on (a lead, a course) are written by the
    # elevated submission flow.
    _controlled_edits = [{
        "rows": True,
        "id": "completed",
        "condition": "Q(state='Completed')",
        "exclusions": ["state", "certificate"],
        "message": "This response has been submitted and can't be changed.",
    }]

    survey = ManyToOne(
        "Survey", related_name="responses", required=True,
        on_delete="CASCADE", index=True, description="Survey",
    )
    company = ManyToOne(
        "Company", related_name="survey_responses", on_delete="CASCADE",
        description="Company", related_field="survey__company",
    )
    respondent = ManyToOne(
        "Contact", related_name="survey_responses", on_delete="SET NULL",
        description="Respondent", hint="Null for anonymous responses.",
    )
    invite = ManyToOne(
        "SurveyInvite", related_name="responses", on_delete="SET NULL",
        description="Invitation",
    )
    email = Char(max_length=255, description="Email")
    ip_address = Char(max_length=64, description="IP Address")

    state = Selection(choices=RESPONSE_STATES, default="In Progress", required=True, description="Status")
    started_at = Datetime(description="Started At")
    completed_at = Datetime(description="Completed At")
    response_token = Char(max_length=64, index=True, description="Response Token")

    # Quiz result
    score = Float(default=0.0, description="Score")
    score_percentage = Float(default=0.0, description="Score %")
    is_passed = Boolean(default=False, description="Passed")
    certificate = ManyToOne(
        "Attachment", related_name="survey_certificates", on_delete="SET NULL",
        description="Certificate",
    )

    answers = OneToMany(related_model="SurveyAnswer", related_name="response", description="Answers")

    # A sitting (see `Survey.start_sitting`): the questions drawn for this respondent, in the
    # order they were drawn, and when their time runs out. Both blank for a survey that asks
    # every question with no clock.
    question_ids = JSON(readonly=True, description="Questions Asked")
    deadline = Datetime(readonly=True, description="Time Runs Out")
    # A test run: someone who builds surveys trying this one (see `Survey.action_test_run`).
    # It is graded like any response but counts nowhere — not in the survey's results,
    # exports or one-response rule, and no module acts on it (no lead, no course progress, no
    # certificate) — so a quiz can be tried before, and while, it is live.
    is_test = Boolean(default=False, readonly=True, index=True, description="Test Run")

    def asked(self, rows):
        """The survey rows this response answers: the drawn questions in their drawn order, or
        every row when nothing was drawn."""
        if not self.question_ids:
            return rows
        by_id = {row.id: row for row in rows}
        return [by_id[qid] for qid in self.question_ids if qid in by_id]

    def is_past_deadline(self):
        return bool(self.deadline) and utc_now() > self.deadline + timedelta(seconds=SITTING_GRACE_SECONDS)

    def seconds_left(self):
        return max(0, int((self.deadline - utc_now()).total_seconds())) if self.deadline else None

    async def saved_payload(self):
        """The answers autosaved on this response, in the shape a submission posts them —
        so a sitting whose time ran out is graded by the same path as one submitted."""
        payload = {}
        for answer in await get_model("SurveyAnswer").filter(
            response=self.id
        ).prefetch_related("selected_choices").all():
            if answer.ranking_value:
                value = list(answer.ranking_value)
            elif answer.matrix_value:
                value = dict(answer.matrix_value)
            elif answer.selected_choices:
                value = [choice.id for choice in answer.selected_choices]
            elif answer.value_text is not None:
                value = answer.value_text
            elif answer.value_number is not None:
                value = answer.value_number
            elif answer.value_date is not None:
                value = answer.value_date.isoformat()
            elif answer.file:
                value = answer.file
            else:
                continue
            payload[answer.question_id] = value
        return payload

    async def issue_certificate(self):
        """Render and freeze the certificate PDF for a passed certification.

        Wired against the survey's ``certificate_report`` (a ReportAction with
        ``store_copy=True``); the generated attachment is stored on the response
        and exposed for public download. Implemented in Phase 4.
        """
        for response in self:
            await response.fetch_related("survey")
            survey = response.survey
            if not survey or not survey.certificate_report_id or not response.is_passed:
                continue
            await response._generate_certificate(survey)

    async def _generate_certificate(self, survey):
        """Render the certificate PDF via the survey's ReportAction and store it
        (as an immutable attachment) on ``certificate`` for public download.

        Rendered as whoever is acting; an anonymous public submission (or a seed) has nobody
        signed in and renders as the survey's company (see `generate_pdf_bytes`)."""
        from fullfinity.engine.reports import generate_pdf_bytes

        content, filename, _media_type = await generate_pdf_bytes(
            survey.certificate_report_id, model="SurveyResponse", instance_ids=[self.id],
            company_id=survey.company_id,
        )
        attachment_id = await get_model("Attachment").create_from_file(
            base64.b64encode(content), filename or "certificate.pdf",
            model="SurveyResponse", record=self.id, field="certificate", is_public=False,
        )
        await self.update(certificate=attachment_id)
        return attachment_id

    async def report_certificate_data(self):
        """Extra data merged (under ``report.*``) into the certificate template."""
        await self.fetch_related("survey", "respondent")
        return {
            "survey_title": self.survey.title if self.survey else "",
            "respondent_name": (self.respondent.name if self.respondent else self.email) or "Participant",
            "score": self.score,
            "score_percentage": self.score_percentage,
            "completed_on": format_localized(self.completed_at, "%d %B %Y") if self.completed_at else "",
        }
