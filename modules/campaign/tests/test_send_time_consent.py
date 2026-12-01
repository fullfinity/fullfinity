# SPDX-License-Identifier: Apache-2.0
"""Consent is re-checked when a queued campaign message LEAVES, not only when it was queued.

A campaign enqueues its audience minus the suppression list, but staggered rows (and
automation steps) wait in the queue — an unsubscribe in between used to be ignored: the
message went out anyway. `Message.send_now` now withholds it (state Withheld, with the
reason), and the campaign counts that recipient as Suppressed, never as Failed or Sent.

Transactional email (no campaign sent it) is NOT withheld for a suppressed address: an
unsubscribe opts out of marketing only, and the list also holds hard bounces.

Run with:
    ./fullfinity-server -c config.yaml test --module campaign -k test_send_time_consent
"""
from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestSendTimeConsent(TestCase):
    async def _queued_campaign(self, name):
        Contact = get_model("Contact")
        lst = (await get_model("AudienceList").create(name=f"{name} List"))[0]
        dana = (await Contact.create(name="Dana", email="dana.consent@example.com"))[0]
        eli = (await Contact.create(name="Eli", email="eli.consent@example.com"))[0]
        for c in (dana, eli):
            await lst.subscribe(c)
        camp = (await get_model("Campaign").create(
            name=name,
            from_email="news@acme.com",
            audience_mode="Audience Lists",
            audience_lists=[["link", lst.id]],
            # Staggered: the second row waits in the queue — the window an opt-out falls into.
            stagger_per_hour=1,
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi"}}],
        ))[0]
        self.assertEqual(await camp.action_send_now(), 2)
        recs = await get_model("CampaignRecipient").filter(campaign=camp.id).prefetch_related("message").all()
        by_email = {r.email: r for r in recs}
        return camp, lst, dana, eli, by_email

    async def _send(self, msg):
        """send_now with the transport replaced, returning whether delivery was attempted."""
        calls = []

        async def fake_deliver(this):
            calls.append(this.id)
            return {}

        with patch.object(type(msg), "_deliver", fake_deliver):
            await msg.send_now()
        return bool(calls)

    async def test_an_unsubscribe_after_queuing_withholds_the_email(self):
        Message = get_model("Message")
        camp, _lst, _dana, _eli, recs = await self._queued_campaign("Consent at send")
        # Dana clicks an unsubscribe link (from an earlier campaign) while this one is queued.
        await get_model("SuppressionList").suppress_email("dana.consent@example.com", reason="One-click unsubscribe")

        dana_msg = await Message.filter(id=recs["dana.consent@example.com"].message_id).first()
        self.assertFalse(await self._send(dana_msg), "a message to an unsubscribed address was delivered")
        dana_msg = await Message.filter(id=dana_msg.id).first()
        self.assertEqual(dana_msg.send_state, "Withheld")
        self.assertIn("dana.consent@example.com", dana_msg.withheld_reason or "")
        self.assertIsNone(dana_msg.next_retry_at, "a withheld message must never be retried")

        # Eli did not opt out: his message still goes.
        eli_msg = await Message.filter(id=recs["eli.consent@example.com"].message_id).first()
        self.assertTrue(await self._send(eli_msg))
        self.assertEqual((await Message.filter(id=eli_msg.id).first()).send_state, "Sent")

        # The ledger and the campaign count Dana as Suppressed — not Sent, not Failed.
        await get_model("Campaign").cron_rollup_stats()
        dana_rec = await get_model("CampaignRecipient").filter(id=recs["dana.consent@example.com"].id).first()
        self.assertEqual(dana_rec.state, "Suppressed")
        camp = await get_model("Campaign").filter(id=camp.id).first()
        self.assertEqual(camp.suppressed_count, 1)
        self.assertEqual(camp.sent_count, 1)

    async def test_the_cron_does_not_pick_a_withheld_message_up_again(self):
        Message = get_model("Message")
        _camp, _lst, _dana, _eli, recs = await self._queued_campaign("Consent no retry")
        await get_model("SuppressionList").suppress_email("dana.consent@example.com")
        dana_msg = await Message.filter(id=recs["dana.consent@example.com"].message_id).first()
        await self._send(dana_msg)
        await dana_msg.action_retry()  # only Queued/Failed may be re-queued
        self.assertEqual((await Message.filter(id=dana_msg.id).first()).send_state, "Withheld")

    async def test_opting_out_of_the_campaigns_list_withholds_the_email(self):
        Message = get_model("Message")
        _camp, lst, dana, _eli, recs = await self._queued_campaign("Consent list opt-out")
        # The preferences page unticks the list: a list opt-out, no global suppression.
        sub = await get_model("ListSubscription").filter(audience_list=lst.id, contact=dana.id).first()
        await sub.opt_out_of_list("Preference update")

        dana_msg = await Message.filter(id=recs["dana.consent@example.com"].message_id).first()
        self.assertFalse(await self._send(dana_msg))
        dana_msg = await Message.filter(id=dana_msg.id).first()
        self.assertEqual(dana_msg.send_state, "Withheld")
        self.assertTrue(dana_msg.withheld_reason)

    async def test_transactional_email_to_a_suppressed_address_is_still_sent(self):
        Message = get_model("Message")
        await get_model("SuppressionList").suppress_email("invoice.consent@example.com")
        msg = (await Message.create(
            name="Your invoice",
            content="<p>Invoice attached.</p>",
            delivery_channel="Email",
            direction="Outbound",
            message_type="Message",
            recipients='["invoice.consent@example.com"]',
            send_state="Queued",
        ))[0]
        self.assertTrue(await self._send(msg), "transactional mail was withheld for a marketing opt-out")
        self.assertEqual((await Message.filter(id=msg.id).first()).send_state, "Sent")


class TestCancelWithholdsTheQueue(TestCase):
    """Cancelling an in-flight campaign used to mark its queued messages Failed — counted as
    failures, though nothing failed. They are now Withheld ("Campaign cancelled") and their
    recipients read Cancelled."""

    async def test_cancel_withholds_queued_messages_and_cancels_recipients(self):
        Contact = get_model("Contact")
        lst = (await get_model("AudienceList").create(name="Cancel List"))[0]
        for n in ("Fay", "Gus"):
            await lst.subscribe((await Contact.create(name=n, email=f"{n.lower()}.cancel@example.com"))[0])
        camp = (await get_model("Campaign").create(
            name="To be cancelled", from_email="news@acme.com",
            audience_mode="Audience Lists", audience_lists=[["link", lst.id]], stagger_per_hour=1,
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi"}}],
        ))[0]
        await camp.action_send_now()
        camp = await get_model("Campaign").filter(id=camp.id).first()

        await camp.action_cancel()

        recs = await get_model("CampaignRecipient").filter(campaign=camp.id).all()
        self.assertEqual({r.state for r in recs}, {"Cancelled"})
        msgs = await get_model("Message").filter(id__in=[r.message_id for r in recs]).all()
        self.assertEqual({m.send_state for m in msgs}, {"Withheld"})
        self.assertEqual({m.withheld_reason for m in msgs}, {"Campaign cancelled"})

        # The rollup keeps them Cancelled — not Suppressed (no one opted out), not Failed.
        await get_model("Campaign").cron_rollup_stats()
        recs = await get_model("CampaignRecipient").filter(campaign=camp.id).all()
        self.assertEqual({r.state for r in recs}, {"Cancelled"})
        camp = await get_model("Campaign").filter(id=camp.id).first()
        self.assertEqual((camp.sent_count, camp.suppressed_count), (0, 0))
