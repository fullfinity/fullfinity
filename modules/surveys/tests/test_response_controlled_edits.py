# SPDX-License-Identifier: Apache-2.0
"""The freeze on a submitted survey response (`SurveyResponse._controlled_edits`).

Run as a REAL surveys role — the harness's ambient elevate() bypasses the freeze — so the
check fires as it does on the form. Both halves: forging a submitted result is refused, and
the certificate (rendered onto a response after it is completed) can still be attached.
"""

import base64

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase

ROLE = "survey_manager_group"


class TestCompletedResponseControlledEdits(TestCase):
    async def _graded_response(self):
        survey = (await get_model("Survey").create([{
            "title": "Locked Quiz", "access_mode": "Anyone with the link", "state": "Open",
            "is_quiz": True, "scoring_mode": "Percentage", "passing_score": 50.0,
        }]))[0]
        question = (await get_model("SurveyQuestion").create([{
            "survey": survey.id, "question_type": "Single Choice", "title": "Two plus two?",
            "is_scored": True, "points": 1.0,
        }]))[0]
        await get_model("SurveyChoice").create([{"question": question.id, "label": "Four", "is_correct": True}])
        wrong = (await get_model("SurveyChoice").create([{"question": question.id, "label": "Five"}]))[0]
        response = await survey.record_response({question.id: wrong.id}, email="taker@locks.io")
        self.assertEqual(response.state, "Completed")
        self.assertFalse(response.is_passed)
        return await get_model("SurveyResponse").filter(id=response.id).first()

    async def test_a_submitted_result_cannot_be_forged(self):
        SurveyResponse = get_model("SurveyResponse")
        response = await self._graded_response()
        async with self.act_as_role(ROLE):
            with self.assertRaises(UserError):
                await SurveyResponse.update([response], is_passed=True, score_percentage=100.0)
            with self.assertRaises(UserError):
                await SurveyResponse.update([response], email="someone.else@locks.io")
            with self.assertRaises(UserError):
                await response.delete()
        response = await SurveyResponse.filter(id=response.id).first()
        self.assertFalse(response.is_passed)

    async def test_certificate_is_still_attached_after_completion(self):
        SurveyResponse = get_model("SurveyResponse")
        response = await self._graded_response()
        attachment_id = await get_model("Attachment").create_from_file(
            base64.b64encode(b"%PDF-1.4 certificate"), "certificate.pdf",
            model="SurveyResponse", record=response.id, field="certificate", is_public=False,
        )
        async with self.act_as_role(ROLE):
            await SurveyResponse.update([response], certificate=attachment_id)
        response = await SurveyResponse.filter(id=response.id).first()
        self.assertEqual(response.certificate_id, attachment_id)
