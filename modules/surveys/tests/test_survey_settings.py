# SPDX-License-Identifier: Apache-2.0
"""Surveys Setup's settings change what they say they change.

"Default Access Mode" and "Store Respondent IP" were shown on the Surveys tab and read by
nothing: every new survey opened as "Anyone with the link" whatever was chosen, and an
identified respondent's IP address was stored with the setting off (its default).

Run: ./fullfinity-server -c config.yaml test --module surveys -k test_survey_settings
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestSurveySettings(TestCase):
    async def _save(self, **vals):
        config = await get_model("Configuration").new(vals)
        await config.action_save()

    async def test_new_survey_takes_the_default_access_mode(self):
        await self._save(surveys_default_access_mode="Logged-in users")
        survey = (await get_model("Survey").create([{"title": "Staff pulse"}]))[0]
        self.assertEqual(survey.access_mode, "Logged-in users")

    async def test_an_explicit_access_mode_wins(self):
        await self._save(surveys_default_access_mode="Logged-in users")
        survey = (await get_model("Survey").create([{"title": "Open poll", "access_mode": "Invited only"}]))[0]
        self.assertEqual(survey.access_mode, "Invited only")

    async def _identified_response(self):
        Survey = get_model("Survey")
        survey = (await Survey.create([{"title": "IP", "access_mode": "Logged-in users", "state": "Open"}]))[0]
        contact = (await get_model("Contact").create(name="Jo Respondent", email="jo.ip@example.com"))[0]
        return await survey.record_response({}, respondent=contact, ip_address="203.0.113.7")

    async def test_ip_is_not_kept_while_the_setting_is_off(self):
        await self._save(surveys_store_respondent_ip=False)
        response = await self._identified_response()
        self.assertFalse(response.ip_address)

    async def test_ip_is_kept_when_the_setting_is_on(self):
        await self._save(surveys_store_respondent_ip=True)
        response = await self._identified_response()
        self.assertEqual(response.ip_address, "203.0.113.7")


class TestQuizNeedsAScoredQuestion(TestCase):
    """A graded quiz with no "Score this question" scored everyone 0% (and passed them all at a
    passing score of 0) without a word. Publishing it is refused now."""

    async def _quiz(self, scored):
        survey = (await get_model("Survey").create([{
            "title": "Quiz", "is_quiz": True, "scoring_mode": "Percentage", "passing_score": 50.0}]))[0]
        await get_model("SurveyQuestion").create([{
            "survey": survey.id, "question_type": "Single Choice", "title": "Pick", "is_scored": scored}])
        return survey

    async def test_a_quiz_without_a_scored_question_cannot_be_published(self):
        from fullfinity.engine.base import ValidationError
        survey = await self._quiz(scored=False)
        with self.assertRaises(ValidationError):
            await survey.action_open()

    async def test_a_quiz_with_a_scored_question_publishes(self):
        survey = await self._quiz(scored=True)
        await survey.action_open()
        self.assertEqual((await get_model("Survey").filter(id=survey.id).first()).state, "Open")
