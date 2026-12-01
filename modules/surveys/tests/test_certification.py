# SPDX-License-Identifier: Apache-2.0
"""Certification — a passed certification quiz issues a real, stored PDF."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestCertification(TestCase):
    async def setUp(self):
        admin = await self.ensure_admin_user()
        if not admin.default_company:
            company = await get_model("Company").filter().first()
            if company:
                await admin.update(default_company=company.id)
        self.act_as(admin)

    async def _cert_quiz(self):
        Survey = get_model("Survey")
        SurveyQuestion = get_model("SurveyQuestion")
        SurveyChoice = get_model("SurveyChoice")
        report = await get_model("ReportAction").filter(identifier="survey_certificate_report").first()
        self.assertIsNotNone(report, "survey_certificate_report ReportAction not seeded")
        survey = (await Survey.create([{
            "title": "Safety Certification", "state": "Open", "is_quiz": True,
            "scoring_mode": "Percentage", "passing_score": 50.0,
            "is_certification": True, "certificate_report": report.id,
        }]))[0]
        q = (await SurveyQuestion.create([{"survey": survey.id, "question_type": "Single Choice",
                                           "title": "Wear a helmet?", "is_scored": True, "points": 1.0}]))[0]
        right = (await SurveyChoice.create([{"question": q.id, "label": "Yes", "is_correct": True}]))[0]
        wrong = (await SurveyChoice.create([{"question": q.id, "label": "No"}]))[0]
        return survey, q, right, wrong

    async def test_pass_issues_certificate(self):
        survey, q, right, wrong = await self._cert_quiz()
        response = await survey.record_response({q.id: right.id}, email="learner@example.com")
        self.assertTrue(response.is_passed)
        refreshed = await get_model("SurveyResponse").filter(id=response.id).first()
        self.assertIsNotNone(refreshed.certificate_id, "no certificate attachment stored on a passed certification")

    async def test_fail_issues_no_certificate(self):
        survey, q, right, wrong = await self._cert_quiz()
        response = await survey.record_response({q.id: wrong.id}, email="learner@example.com")
        self.assertFalse(response.is_passed)
        refreshed = await get_model("SurveyResponse").filter(id=response.id).first()
        self.assertIsNone(refreshed.certificate_id)

    async def test_certificate_data_method_shape(self):
        survey, q, right, wrong = await self._cert_quiz()
        response = await survey.record_response({q.id: right.id}, email="learner@example.com")
        data = await response.report_certificate_data()
        self.assertEqual(data["survey_title"], "Safety Certification")
        self.assertEqual(data["score_percentage"], 100.0)
        self.assertIn("respondent_name", data)


class TestASubmittedResponseIsNotReopened(TestCertification):
    """A resume token resumes a response still being written — never a submitted one.

    Both resume lookups ignored the state, and the one-response rule let a matching token
    through, so a failed certification could be resubmitted with its own token until it
    passed — under "One per email" too — and its completion effects ran again.
    """

    async def test_a_failed_certification_cannot_be_resubmitted_with_its_token(self):
        from fullfinity.engine.base import UserError

        survey, q, right, wrong = await self._cert_quiz()
        await survey.update(one_response_per="One per email")
        failed = await survey.record_response({q.id: wrong.id}, email="retake@example.com")
        self.assertFalse(failed.is_passed)

        with self.assertRaises(UserError):
            await survey.record_response(
                {q.id: right.id}, email="retake@example.com", response_token=failed.response_token,
            )
        again = await get_model("SurveyResponse").filter(id=failed.id).first()
        self.assertFalse(again.is_passed, "the submitted response was re-graded")
        self.assertIsNone(again.certificate_id)

    async def test_an_autosave_does_not_touch_a_submitted_response(self):
        survey, q, right, wrong = await self._cert_quiz()
        done = await survey.record_response({q.id: wrong.id}, email="draft@example.com")
        result = await survey.save_partial(
            {q.id: right.id}, email="draft@example.com", response_token=done.response_token,
        )
        self.assertIsNone(result)
        answers = await get_model("SurveyAnswer").filter(response=done.id).all()
        self.assertEqual(len(answers), 1)

    async def test_a_draft_is_still_resumed_and_submitted(self):
        survey, q, right, wrong = await self._cert_quiz()
        draft = await survey.save_partial({q.id: wrong.id}, email="resume@example.com")
        self.assertEqual(draft.state, "In Progress")
        done = await survey.record_response(
            {q.id: right.id}, email="resume@example.com", response_token=draft.response_token,
        )
        self.assertEqual(done.id, draft.id, "resuming a draft opened a second response")
        self.assertTrue(done.is_passed)
