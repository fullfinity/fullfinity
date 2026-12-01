# SPDX-License-Identifier: Apache-2.0
"""Sittings: a timed survey, or one that draws its questions, is answered through a response the
server started — so the clock cannot be reset by reloading, the drawn set cannot be swapped for
an easier one, and what is graded after time runs out is what was saved before it did."""
from datetime import timedelta

from fullfinity.engine.base import UserError, ValidationError, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now


class SittingBase(TestCase):
    async def _exam(self, questions=6, draw=None, minutes=0, state="Open"):
        Survey = get_model("Survey")
        survey = (await Survey.create([{
            "title": "Timed Exam", "access_mode": "Logged-in users", "state": "Draft",
            "is_quiz": True, "scoring_mode": "Percentage", "passing_score": 75.0,
            "time_limit": minutes, "question_count": draw,
        }]))[0]
        self.right = {}
        self.wrong = {}
        for n in range(questions):
            q = (await get_model("SurveyQuestion").create([{
                "survey": survey.id, "question_type": "Single Choice", "title": f"Question {n}",
                "is_scored": True, "points": 1.0, "required": True, "sequence": n,
            }]))[0]
            self.right[q.id] = (await get_model("SurveyChoice").create([{
                "question": q.id, "label": "Right", "is_correct": True, "points": 1.0}]))[0].id
            self.wrong[q.id] = (await get_model("SurveyChoice").create([{
                "question": q.id, "label": "Wrong"}]))[0].id
        if state == "Open":
            await survey.action_open()
        return await Survey.filter(id=survey.id).first()

    async def _person(self, name="Sam Candidate"):
        return (await get_model("Contact").create([{"name": name, "entity_type": "Person"}]))[0]

    async def _reload(self, response):
        return await get_model("SurveyResponse").filter(id=response.id).first()


class TestDraw(SittingBase):
    async def test_each_sitting_asks_its_own_drawn_questions(self):
        survey = await self._exam(questions=6, draw=3)
        sitting = await survey.start_sitting(respondent=await self._person())
        self.assertEqual(len(sitting.question_ids), 3)
        self.assertEqual(len(set(sitting.question_ids)), 3)
        config = await survey.to_public_config(submit_url="/x/submit", sitting=sitting)
        self.assertEqual([q["id"] for q in config["questions"]], sitting.question_ids)
        self.assertEqual(config["resume_token"], sitting.response_token)

    async def test_only_the_drawn_questions_are_graded(self):
        survey = await self._exam(questions=6, draw=3)
        person = await self._person()
        sitting = await survey.start_sitting(respondent=person)
        response = await survey.record_response(
            {qid: self.right[qid] for qid in sitting.question_ids},
            respondent=person, response_token=sitting.response_token)
        self.assertEqual((response.score_percentage, response.is_passed), (100.0, True))

    async def test_reloading_resumes_the_same_sitting(self):
        survey = await self._exam(questions=6, draw=3, minutes=45)
        person = await self._person()
        first = await survey.start_sitting(respondent=person)
        again = await survey.start_sitting(respondent=person)
        self.assertEqual((again.id, again.question_ids), (first.id, first.question_ids))

    async def test_a_draw_larger_than_the_pool_cannot_open(self):
        survey = await self._exam(questions=2, draw=5, state="Draft")
        with self.assertRaises(ValidationError):
            await survey.action_open()


class TestClock(SittingBase):
    async def test_a_timed_survey_needs_its_sitting(self):
        survey = await self._exam(questions=2, minutes=30)
        with self.assertRaises(UserError):
            await survey.record_response({}, respondent=await self._person())

    async def test_after_the_deadline_the_saved_answers_are_graded(self):
        survey = await self._exam(questions=4, minutes=30)
        person = await self._person()
        sitting = await survey.start_sitting(respondent=person)
        qids = list(self.right)
        # Saved in time: two right, the rest unanswered.
        await survey.save_partial({qids[0]: self.right[qids[0]], qids[1]: self.right[qids[1]]},
                                  respondent=person, response_token=sitting.response_token)
        await sitting.update(deadline=utc_now() - timedelta(minutes=5))
        # A late save changes nothing, and neither do the answers the late submit carries.
        await survey.save_partial({qid: self.right[qid] for qid in qids},
                                  respondent=person, response_token=sitting.response_token)
        response = await survey.record_response(
            {qid: self.right[qid] for qid in qids}, respondent=person,
            response_token=sitting.response_token)
        self.assertEqual((response.state, response.score_percentage, response.is_passed),
                         ("Completed", 50.0, False))

    async def test_an_abandoned_sitting_is_graded_when_its_time_runs_out(self):
        survey = await self._exam(questions=2, minutes=30)
        person = await self._person()
        sitting = await survey.start_sitting(respondent=person)
        qid = list(self.right)[0]
        await survey.save_partial({qid: self.right[qid]}, respondent=person,
                                  response_token=sitting.response_token)
        await sitting.update(deadline=utc_now() - timedelta(minutes=5))
        await get_model("Survey").cron_finish_expired_sittings()
        sitting = await self._reload(sitting)
        self.assertEqual((sitting.state, sitting.score_percentage), ("Completed", 50.0))

    async def test_the_clock_is_sent_to_the_page(self):
        survey = await self._exam(questions=2, minutes=45)
        sitting = await survey.start_sitting(respondent=await self._person())
        config = await survey.to_public_config(submit_url="/x/submit", sitting=sitting)
        self.assertGreater(config["seconds_left"], 44 * 60)
