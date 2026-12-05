# SPDX-License-Identifier: Apache-2.0
"""A campaign that cannot send correctly says so — it never sends something else instead.

Three ways it used to fail quietly:

- a scheduled send that raised (an empty audience, a missing channel) was logged and left
  Scheduled, retried every run forever with nothing on the campaign saying why;
- a filtered audience whose filter could not be evaluated dropped each row it raised on, so
  a broken segment became "no eligible recipients" (or a silent subset of the audience);
- a subject whose merge fields did not render was sent as its raw text — "Hi {{ contact.name ".

Run with:
    ./fullfinity-server -c config.yaml test --module campaign -k test_send_failures
"""
from datetime import timedelta

from jinja2 import TemplateSyntaxError

from fullfinity.engine.base import ValidationError, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now


class TestSendFailuresAreVisible(TestCase):
    async def test_a_scheduled_send_that_cannot_go_is_failed_with_the_reason(self):
        Campaign = get_model("Campaign")
        empty = (await get_model("AudienceList").create(name="Nobody Here"))[0]
        camp = (await Campaign.create(
            name="Scheduled to nobody",
            from_email="news@acme.com",
            audience_mode="Audience Lists",
            audience_lists=[["link", empty.id]],
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi"}}],
        ))[0]
        await camp.action_schedule(utc_now() - timedelta(minutes=1))

        self.assertEqual(await Campaign.cron_send_scheduled(), 1, "the due campaign was not queued")
        self.assertEqual(await Campaign.cron_send_scheduled(), 0, "it was queued twice")
        await self.run_jobs()

        camp = await Campaign.filter(id=camp.id).first()
        self.assertEqual(camp.state, "Failed", "left Scheduled, to be retried every run forever")
        notes = await get_model("Message").filter(
            model="Campaign", document=camp.id, message_type="Note").all()
        self.assertTrue(any("did not go out" in (n.content or "") for n in notes),
                        "nothing on the campaign says why it did not send")

    async def test_an_unevaluable_audience_filter_is_an_error_not_an_empty_audience(self):
        await get_model("Contact").create(name="Filter Row", email="row@example.com")
        camp = (await get_model("Campaign").create(
            name="Broken segment",
            audience_mode="Filtered Records",
            recipient_filter={"type": "group", "match": "ALL", "conditions": [
                {"type": "condition", "field": "name", "operator": "sounds like", "value": "x"},
            ]},
        ))[0]
        with self.assertRaises(ValidationError):
            await camp._resolve_recipients()

    async def test_a_subject_that_does_not_render_is_never_sent_raw(self):
        camp = (await get_model("Campaign").create(
            name="Bad subject", subject="Hi {{ contact.name ",
        ))[0]
        with self.assertRaises(TemplateSyntaxError):
            camp._render_subject_for(None, None)
