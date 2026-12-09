# SPDX-License-Identifier: Apache-2.0
"""A test run: whoever builds a survey can take it — in Draft, past its access mode and its
one-response rule — and the run is graded but counted nowhere: not in the survey's figures,
results, export or response list, and never resumed as (or resuming) a real response.

Before: the only way to try a survey was its live link, as a respondent. A course's quiz refused
its own author ("Enroll in … to take this"), and a draft survey could not be submitted at all.
"""
import base64

from fullfinity.engine.base import AccessError, UserError, get_model

from fullfinity.modules.surveys.tests.test_public_access import (
    SurveyAccessBase, _Req, _controller, _guest_controller,
)
from fullfinity.modules.surveys.tests.test_sittings import SittingBase


class TestTestRunCountsNowhere(SurveyAccessBase):
    async def test_a_draft_survey_can_be_test_run(self):
        survey, q_text, _ = await self._survey(state="Draft")
        tester = (await get_model("Contact").create([{"name": "Builder", "entity_type": "Person"}]))[0]
        response = await survey.record_response({q_text.id: "trying it"}, respondent=tester, test=True)
        self.assertEqual((response.state, response.is_test, response.respondent_id),
                         ("Completed", True, tester.id))

    async def test_a_test_run_is_left_out_of_every_figure(self):
        survey, q_text, _ = await self._survey(one_response_per="One per email",
                                               access_mode="Logged-in users")
        tester = (await get_model("Contact").create([{"name": "Builder", "entity_type": "Person"}]))[0]
        await survey.record_response({q_text.id: "trial one"}, respondent=tester, test=True)
        await survey.record_response({q_text.id: "trial two"}, respondent=tester, test=True)
        await survey.record_response({q_text.id: "real"}, email="someone@example.test")

        survey = await get_model("Survey").filter(id=survey.id).first()
        self.assertEqual((survey.response_count, survey.completed_count), (1, 1))
        self.assertEqual((await survey.results_data())["kpis"]["responses"], 1)
        csv_text = base64.b64decode((await survey.action_export_responses_csv())["content"]).decode()
        self.assertIn("real", csv_text)
        self.assertNotIn("trial", csv_text)
        action = await survey.action_view_responses()
        self.assertIn("is_test=False", str(action))

    async def test_a_test_run_does_not_spend_the_one_response(self):
        survey, q_text, _ = await self._survey(one_response_per="One per email",
                                               access_mode="Logged-in users")
        tester = (await get_model("Contact").create([{"name": "Builder", "entity_type": "Person"}]))[0]
        await survey.record_response({q_text.id: "test"}, respondent=tester,
                                     email="me@example.test", test=True)
        real = await survey.record_response({q_text.id: "real"}, email="me@example.test")
        self.assertFalse(real.is_test)

    async def test_a_test_token_never_finishes_a_real_response(self):
        survey, q_text, _ = await self._survey()
        draft = await survey.save_partial({q_text.id: "half"})
        response = await survey.record_response(
            {q_text.id: "x"}, response_token=draft.response_token, test=True)
        self.assertNotEqual(response.id, draft.id)
        draft = await get_model("SurveyResponse").filter(id=draft.id).first()
        self.assertEqual((draft.state, draft.is_test), ("In Progress", False))

    async def test_starting_again_clears_the_finished_test_runs(self):
        survey, q_text, _ = await self._survey()
        tester = (await get_model("Contact").create([{"name": "Builder", "entity_type": "Person"}]))[0]
        await survey.record_response({q_text.id: "one"}, respondent=tester, test=True)
        draft = await survey.save_partial({q_text.id: "two"}, respondent=tester, test=True)
        await survey.discard_finished_test_runs(tester)
        left = await get_model("SurveyResponse").filter(survey=survey.id).all()
        self.assertEqual([r.id for r in left], [draft.id])


class TestTestRunRoutes(SurveyAccessBase):
    async def test_only_a_survey_builder_may_submit_a_test_run(self):
        survey, q_text, _ = await self._survey(state="Draft")
        with self.assertRaises(AccessError):
            await (await _guest_controller()).survey_submit_test(
                _Req({"answers": {str(q_text.id): "x"}}), survey.public_token)
        self.assertIsNone(await get_model("SurveyResponse").filter(survey=survey.id).first())

    async def test_a_builder_submits_a_test_run_of_a_draft(self):
        survey, q_text, _ = await self._survey(state="Draft", access_mode="Invited only")
        self.act_as(await self.ensure_admin_user())
        resp = await (await _controller()).survey_submit_test(
            _Req({"answers": {str(q_text.id): "x"}}), survey.public_token)
        self.assertEqual(resp.status_code, 200)
        response = await get_model("SurveyResponse").filter(survey=survey.id).first()
        self.assertTrue(response.is_test)
        self.assertIsNotNone(response.respondent_id)

    async def test_the_survey_offers_its_test_run_link(self):
        survey, _, _ = await self._survey(state="Draft")
        action = await survey.action_test_run()
        self.assertEqual(action["url"], f"/survey/test/{survey.public_token}")


class TestTestRunSittings(SittingBase):
    async def test_a_test_sitting_and_a_real_one_are_kept_apart(self):
        survey = await self._exam(questions=4, draw=2, minutes=30)
        person = await self._person()
        real = await survey.start_sitting(respondent=person)
        test = await survey.start_sitting(respondent=person, test=True)
        self.assertNotEqual(real.id, test.id)
        self.assertTrue(test.is_test)
        self.assertEqual((await survey.start_sitting(respondent=person, test=True)).id, test.id)
        self.assertEqual((await survey.start_sitting(respondent=person)).id, real.id)

    async def test_a_draft_exam_can_be_test_sat_and_graded(self):
        survey = await self._exam(questions=4, draw=2, minutes=30, state="Draft")
        person = await self._person()
        sitting = await survey.start_sitting(respondent=person, test=True)
        response = await survey.record_response(
            {qid: self.right[qid] for qid in sitting.question_ids},
            respondent=person, response_token=sitting.response_token, test=True)
        self.assertEqual((response.id, response.is_passed, response.is_test), (sitting.id, True, True))
        # The real path cannot finish a test sitting.
        with self.assertRaises(UserError):
            await survey.record_response({}, respondent=person, response_token=sitting.response_token)
