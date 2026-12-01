# SPDX-License-Identifier: Apache-2.0
"""Survey invitations are sent from a shipped, translatable email template.

The invitation used to be an f-string in `Survey.action_send_invites` — "Hi …, You've been
invited…", "Open the survey" — so no catalogue could reach it: a contact who reads Arabic got
an English invitation, and a business could not reword it. It is the `survey_invitation_template`
EmailTemplate now (data/), rendered per invitation in the recipient's language.

Run: ./fullfinity-server -c config.yaml test --module surveys -k test_invitation_email
"""

from pathlib import Path
from unittest.mock import AsyncMock, patch

from fullfinity.engine.base import get_model
from fullfinity.modules.surveys.tests.test_public_flow import SurveyFlowBase


class TestInvitationEmail(SurveyFlowBase):
    async def _send(self, translations):
        survey, *_ = await self._published_survey(access_mode="Invited only")
        contact = (await get_model("Contact").create([{"name": "Rana Haddad", "email": "rana@example.com"}]))[0]
        invite = (await get_model("SurveyInvite").create(
            [{"survey": survey.id, "contact": contact.id, "email": "rana@example.com"}]))[0]
        queue = AsyncMock()
        with patch("fullfinity.modules.core.models.email_template.load_translations_for_language",
                   new=AsyncMock(return_value=translations)), \
                patch.object(get_model("Message"), "queue_email", new=queue):
            await survey.action_send_invites()
        self.assertEqual(queue.await_count, 1)
        return survey, invite, queue.await_args.kwargs

    async def test_the_template_ships(self):
        template = await get_model("EmailTemplate").filter(identifier="survey_invitation_template").first()
        self.assertIsNotNone(template, "the invitation template is loaded from data/ on install")

    async def test_the_invitation_renders_from_the_template(self):
        survey, invite, sent = await self._send({})
        self.assertIn(survey.title, sent["subject"])
        self.assertIn("Rana Haddad", sent["body"])
        self.assertIn(f"/survey/{invite.token}", sent["body"])
        self.assertIn("Open the survey", sent["body"])

    async def test_the_invitation_is_translated(self):
        _survey, _invite, sent = await self._send({
            "You're invited: {title}": "دعوة: {title}",
            "Open the survey": "افتح الاستبيان",
        })
        self.assertTrue(sent["subject"].startswith("دعوة:"), sent["subject"])
        self.assertIn("افتح الاستبيان", sent["body"])
        self.assertNotIn("Open the survey", sent["body"])

    async def test_the_wording_is_extracted_for_translation(self):
        from fullfinity.engine.translation import extract_module_strings

        strings = set(extract_module_strings(Path(__file__).resolve().parents[1]))
        for text in ("You're invited: {title}", "Open the survey",
                     "You've been invited to take the survey {title}."):
            self.assertIn(text, strings)
