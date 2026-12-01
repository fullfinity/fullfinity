# SPDX-License-Identifier: Apache-2.0
"""Public-taking integration tests — drive the SurveyController surface (config
serialization + submit) without the HTTP/web-shell wrapper, the way the portal
smoke test drives its controller. Verifies the wiring between the routes and the
engine: token→survey resolution, to_public_config shape, and submit recording a
response through record_response.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, elevate, UserError

from fullfinity.modules.surveys.routes.survey import SurveyController


class _FakeClient:
    host = "203.0.113.9"


class _FakeRequest:
    client = _FakeClient()


class SurveyFlowBase(TestCase):
    async def _published_survey(self, **kw):
        Survey = get_model("Survey")
        SurveyQuestion = get_model("SurveyQuestion")
        SurveyChoice = get_model("SurveyChoice")
        defaults = dict(title="Feedback", access_mode="Anyone with the link", state="Open")
        defaults.update(kw)
        survey = (await Survey.create([defaults]))[0]
        q_text = (await SurveyQuestion.create([{"survey": survey.id, "question_type": "Short Text", "title": "Name", "sequence": 10}]))[0]
        q_choice = (await SurveyQuestion.create([{"survey": survey.id, "question_type": "Single Choice", "title": "Rate us", "sequence": 20, "required": True}]))[0]
        good = (await SurveyChoice.create([{"question": q_choice.id, "label": "Great"}]))[0]
        await SurveyChoice.create([{"question": q_choice.id, "label": "Poor"}])
        return survey, q_text, q_choice, good


class TestPublicConfig(SurveyFlowBase):
    async def test_config_serializes_questions_and_choices(self):
        survey, q_text, q_choice, good = await self._published_survey()
        config = await survey.to_public_config(submit_url="/survey/s/tok/submit")
        self.assertEqual(config["title"], "Feedback")
        self.assertEqual(config["submit_url"], "/survey/s/tok/submit")
        self.assertEqual(len(config["questions"]), 2)
        choice_q = next(q for q in config["questions"] if q["id"] == q_choice.id)
        self.assertEqual(choice_q["type"], "Single Choice")
        self.assertTrue(choice_q["required"])
        self.assertEqual({c["label"] for c in choice_q["choices"]}, {"Great", "Poor"})

    async def test_survey_by_public_token(self):
        survey, *_ = await self._published_survey()
        controller = SurveyController()
        with elevate():
            found = await controller._survey_by_public(survey.public_token)
        self.assertIsNotNone(found)
        self.assertEqual(found.id, survey.id)


class TestPublicSubmit(SurveyFlowBase):
    async def test_submit_records_a_response(self):
        survey, q_text, q_choice, good = await self._published_survey()
        controller = SurveyController()
        body = {"answers": {str(q_text.id): "Ada", str(q_choice.id): good.id}}
        with elevate():
            result = await controller._survey_do_submit(_FakeRequest(), survey, body, invite=None)
        self.assertTrue(result["ok"])
        SurveyResponse = get_model("SurveyResponse")
        responses = await SurveyResponse.filter(survey=survey.id, state="Completed").all()
        self.assertEqual(len(responses), 1)
        # Anonymous survey: IP from the request is NOT stored.
        self.assertFalse(responses[0].ip_address)

    async def test_submit_rejects_when_not_open(self):
        survey, q_text, q_choice, good = await self._published_survey(state="Draft")
        controller = SurveyController()
        with elevate():
            with self.assertRaises(UserError):
                await controller._survey_do_submit(_FakeRequest(), survey, {"answers": {}}, invite=None)

    async def test_quiz_submit_returns_score(self):
        Survey = get_model("Survey")
        SurveyQuestion = get_model("SurveyQuestion")
        SurveyChoice = get_model("SurveyChoice")
        survey = (await Survey.create([{"title": "Quiz", "state": "Open", "is_quiz": True,
                                        "scoring_mode": "Percentage", "passing_score": 50.0}]))[0]
        q = (await SurveyQuestion.create([{"survey": survey.id, "question_type": "Single Choice",
                                           "title": "2+2", "is_scored": True, "points": 1.0}]))[0]
        right = (await SurveyChoice.create([{"question": q.id, "label": "4", "is_correct": True}]))[0]
        await SurveyChoice.create([{"question": q.id, "label": "5"}])
        controller = SurveyController()
        with elevate():
            result = await controller._survey_do_submit(_FakeRequest(), survey, {"answers": {str(q.id): right.id}}, invite=None)
        self.assertEqual(result["score_percentage"], 100.0)
        self.assertTrue(result["is_passed"])


class TestCsvExport(SurveyFlowBase):
    async def test_export_returns_csv_with_a_row_per_response(self):
        import base64
        survey, q_text, q_choice, good = await self._published_survey()
        await survey.record_response({q_text.id: "Ada", q_choice.id: good.id})
        await survey.record_response({q_text.id: "Grace", q_choice.id: good.id})
        result = await survey.action_export_responses_csv()
        self.assertEqual(result["type"], "file_download")
        self.assertEqual(result["mimetype"], "text/csv")
        csv_text = base64.b64decode(result["content"]).decode("utf-8")
        lines = [ln for ln in csv_text.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 3)  # header + 2 responses
        self.assertIn("Name", lines[0])       # question title as a column
        self.assertIn("Ada", csv_text)
        self.assertIn("Great", csv_text)      # choice label rendered


class TestInvitations(SurveyFlowBase):
    async def setUp(self):
        admin = await self.ensure_admin_user()
        self.act_as(admin)

    async def test_send_invites_queues_and_marks_sent(self):
        SurveyInvite = get_model("SurveyInvite")
        survey, *_ = await self._published_survey(access_mode="Invited only")
        inv1 = (await SurveyInvite.create([{"survey": survey.id, "email": "a@example.com"}]))[0]
        inv2 = (await SurveyInvite.create([{"survey": survey.id, "email": "b@example.com"}]))[0]
        result = await survey.action_send_invites()
        self.assertIn("2", result["message"])
        for inv in (inv1, inv2):
            refreshed = await SurveyInvite.filter(id=inv.id).first()
            self.assertEqual(refreshed.state, "Sent")
            self.assertIsNotNone(refreshed.sent_at)

    async def test_send_invites_rejects_non_invited_survey(self):
        survey, *_ = await self._published_survey(access_mode="Anyone with the link")
        with self.assertRaises(UserError):
            await survey.action_send_invites()


class TestInvitedFlow(SurveyFlowBase):
    async def test_invited_submit_ties_to_contact(self):
        Contact = get_model("Contact")
        SurveyInvite = get_model("SurveyInvite")
        contact = (await Contact.create([{"name": "Invited Person"}]))[0]
        survey, q_text, q_choice, good = await self._published_survey(access_mode="Invited only")
        invite = (await SurveyInvite.create([{"survey": survey.id, "contact": contact.id, "email": "ip@x.com"}]))[0]
        await invite.fetch_related("survey", "contact")
        controller = SurveyController()
        body = {"answers": {str(q_choice.id): good.id}}
        with elevate():
            result = await controller._survey_do_submit(_FakeRequest(), survey, body, invite=invite)
        self.assertTrue(result["ok"])
        SurveyResponse = get_model("SurveyResponse")
        resp = await SurveyResponse.filter(survey=survey.id).first()
        self.assertEqual(resp.respondent_id, contact.id)
        self.assertEqual(resp.email, "ip@x.com")
