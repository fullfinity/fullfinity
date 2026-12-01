# SPDX-License-Identifier: Apache-2.0
"""campaign_messaging bridge tests — the SMS/WhatsApp channel hooks over the shared audience
and suppression machinery. The actual provider send needs a BYOK integration, so these cover
resolution/eligibility (the bridge's logic), not the outbound transport."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestPhoneChannels(TestCase):
    async def _list_with_contacts(self):
        Contact = get_model("Contact")
        AudienceList = get_model("AudienceList")
        c1 = (await Contact.create(name="Pat", email="pat@example.com", phone="+15551111111"))[0]
        c2 = (await Contact.create(name="Sam", email="sam@example.com", phone="+15552222222"))[0]
        c3 = (await Contact.create(name="Lee", email="lee@example.com"))[0]  # no phone
        lst = (await AudienceList.create(name="SMS List"))[0]
        for c in (c1, c2, c3):
            await lst.subscribe(c)
        return lst, c1, c2, c3

    async def test_sms_resolves_phone_recipients(self):
        Campaign = get_model("Campaign")
        lst, c1, c2, c3 = await self._list_with_contacts()
        camp = (await Campaign.create(
            name="SMS Blast",
            channel="SMS",
            sms_body="Hi {{ contact.name }}",
            audience_mode="Audience Lists",
            audience_lists=[["link", lst.id]],
        ))[0]

        self.assertTrue(camp._channel_supported())
        self.assertEqual(camp._recipient_snapshot_field(), "number")
        recipients = await camp._resolve_recipients()
        addrs = {a for (_r, _c, a) in recipients}
        self.assertEqual(addrs, {"+15551111111", "+15552222222"})  # Lee excluded (no phone)

    async def test_phone_suppression(self):
        Campaign = get_model("Campaign")
        SuppressionList = get_model("SuppressionList")
        lst, c1, c2, c3 = await self._list_with_contacts()
        await SuppressionList.suppress_phone("+15551111111")
        camp = (await Campaign.create(
            name="SMS Blast 2",
            channel="SMS",
            audience_mode="Audience Lists",
            audience_lists=[["link", lst.id]],
        ))[0]
        recipients = await camp._resolve_recipients()
        addrs = {a for (_r, _c, a) in recipients}
        self.assertEqual(addrs, {"+15552222222"})

    async def test_whatsapp_requires_template_or_window(self):
        Campaign = get_model("Campaign")
        WhatsAppTemplate = get_model("WhatsAppTemplate")
        lst, c1, c2, c3 = await self._list_with_contacts()

        camp = (await Campaign.create(
            name="WA Blast",
            channel="WhatsApp",
            audience_mode="Audience Lists",
            audience_lists=[["link", lst.id]],
        ))[0]
        # No template and nobody inside the 24h window → nobody eligible.
        self.assertEqual(await camp._resolve_recipients(), [])

        # With an approved template every phone contact becomes reachable.
        tmpl = (await WhatsAppTemplate.create(
            display_name="Promo", name="promo_2026", status="Approved",
            body="Hi {{1}}, check out {{2}}.",
        ))[0]
        await camp.update(whatsapp_template=tmpl.id)
        camp = await Campaign.filter(id=camp.id).first()
        recipients = await camp._resolve_recipients()
        addrs = {a for (_r, _c, a) in recipients}
        self.assertEqual(addrs, {"+15551111111", "+15552222222"})

    async def test_email_channel_unaffected(self):
        Campaign = get_model("Campaign")
        lst, c1, c2, c3 = await self._list_with_contacts()
        camp = (await Campaign.create(
            name="Email still works",
            channel="Email",
            from_email="news@acme.com",
            audience_mode="Audience Lists",
            audience_lists=[["link", lst.id]],
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi"}}],
        ))[0]
        self.assertEqual(camp._recipient_snapshot_field(), "email")
        recipients = await camp._resolve_recipients()
        # All three resolve by email (phones irrelevant on the email channel).
        addrs = {a for (_r, _c, a) in recipients}
        self.assertEqual(addrs, {"pat@example.com", "sam@example.com", "lee@example.com"})


class TestTextThatDoesNotRenderIsNotSent(TestCase):
    """An SMS/WhatsApp body whose merge fields fail to render used to fall back to the raw
    template, so customers received the literal `{{ contact.name }` markup and it counted as
    delivered. It now stops the message being built."""

    async def test_a_broken_template_raises_instead_of_sending_markup(self):
        from jinja2 import TemplateSyntaxError

        camp = (await get_model("Campaign").create(
            name="Broken SMS", channel="SMS", sms_body="Hi {{ contact.name ",
        ))[0]
        with self.assertRaises(TemplateSyntaxError):
            camp._render_text(camp.sms_body, None, None)


class TestSmsConsentKeywords(TestCase):
    """A STOP reply opts the number out of campaigns; START opts it back in. It used to be
    filed as an ordinary message and nothing else: the person who texted STOP kept getting
    every SMS campaign, and nothing raised."""

    async def _reply(self, number, body, channel="SMS"):
        return await get_model("Message").record_inbound(None, from_number=number, body=body, channel=channel)

    async def test_stop_and_its_synonyms_suppress_the_number(self):
        SuppressionList = get_model("SuppressionList")
        for i, word in enumerate(("STOP", " unsubscribe ", "Cancel", "end", "QUIT.", "stopall")):
            number = f"+1415555030{i}"
            msg = await self._reply(number, word)
            self.assertEqual(msg.content, word, "the reply is still filed on the timeline")
            self.assertEqual(await SuppressionList.suppressed_phones([number]), {number}, word)

    async def test_a_sentence_containing_stop_is_not_an_opt_out(self):
        await self._reply("+14155550310", "please stop by the shop tomorrow")
        self.assertEqual(await get_model("SuppressionList").suppressed_phones(["+14155550310"]), set())

    async def test_start_resubscribes(self):
        SuppressionList = get_model("SuppressionList")
        await self._reply("+1 (415) 555-0311", "STOP")
        self.assertTrue(await SuppressionList.suppressed_phones(["+14155550311"]))
        await self._reply("+14155550311", "start")
        self.assertEqual(await SuppressionList.suppressed_phones(["+14155550311"]), set())
        await self._reply("+14155550311", "STOP")
        self.assertEqual(await SuppressionList.filter(phone="+14155550311").count(), 1,
                         "a second STOP reactivates the same entry")
        self.assertTrue(await SuppressionList.suppressed_phones(["+14155550311"]))

    async def test_a_stopped_number_is_dropped_from_the_next_sms_campaign(self):
        Contact = get_model("Contact")
        AudienceList = get_model("AudienceList")
        c1 = (await Contact.create(name="Stopper", phone="+14155550320"))[0]
        c2 = (await Contact.create(name="Stayer", phone="+14155550321"))[0]
        lst = (await AudienceList.create(name="Keyword List"))[0]
        for c in (c1, c2):
            await lst.subscribe(c)
        await self._reply("+14155550320", "STOP")
        camp = (await get_model("Campaign").create(
            name="After STOP", channel="SMS", sms_body="Hi",
            audience_mode="Audience Lists", audience_lists=[["link", lst.id]],
        ))[0]
        addrs = {a for (_r, _c, a) in await camp._resolve_recipients()}
        self.assertEqual(addrs, {"+14155550321"})


class TestStopAfterQueuingWithholdsTheSend(TestCase):
    """An SMS/WhatsApp already queued (a staggered campaign row, an automation step) used to
    go out after the recipient texted STOP: suppression was only checked at enqueue. It is now
    checked when the message leaves — and for EVERY text to that number, transactional
    included, because the carrier opts the number out of everything from the sender (Twilio
    rejects it with 21610) until it replies START."""

    async def _reply(self, number, body):
        return await get_model("Message").record_inbound(None, from_number=number, body=body, channel="SMS")

    async def _queued_text(self, number, channel="SMS", name="Text"):
        from datetime import timedelta
        from fullfinity.engine.utils import utc_now
        return (await get_model("Message").create(
            name=name, content="Hello", delivery_channel=channel, direction="Outbound",
            message_type="Message", to_number=number, send_state="Queued",
            scheduled_at=utc_now() + timedelta(hours=2),
        ))[0]

    async def _send(self, msg):
        from unittest.mock import patch
        calls = []

        async def fake_deliver(this):
            calls.append(this.id)
            return {}

        with patch.object(type(msg), "_deliver", fake_deliver):
            await msg.send_now()
        return bool(calls)

    async def test_a_queued_campaign_sms_is_withheld_after_stop(self):
        Message = get_model("Message")
        CampaignRecipient = get_model("CampaignRecipient")
        contact = (await get_model("Contact").create(name="Late Stopper", phone="+14155550340"))[0]
        camp = (await get_model("Campaign").create(name="Queued SMS", channel="SMS", sms_body="Hi"))[0]
        await camp.update(state="Sending")
        msg = await self._queued_text("+14155550340", name="Queued SMS")
        rec = (await CampaignRecipient.create(
            campaign=camp.id, contact=contact.id, message=msg.id, number="+14155550340", state="Outgoing",
        ))[0]

        await self._reply("+14155550340", "STOP")

        self.assertFalse(await self._send(msg), "a queued SMS was delivered after the number replied STOP")
        msg = await Message.filter(id=msg.id).first()
        self.assertEqual(msg.send_state, "Withheld")
        self.assertIn("+14155550340", msg.withheld_reason or "")
        self.assertIsNone(msg.next_retry_at)

        await get_model("Campaign").cron_rollup_stats()
        self.assertEqual((await CampaignRecipient.filter(id=rec.id).first()).state, "Suppressed")
        camp = await get_model("Campaign").filter(id=camp.id).first()
        self.assertEqual((camp.suppressed_count, camp.sent_count), (1, 0))

    async def test_a_transactional_text_to_a_stopped_number_is_withheld_too(self):
        msg = await self._queued_text("+14155550341", name="Appointment reminder")
        await self._reply("+14155550341", "STOP")
        self.assertFalse(await self._send(msg))
        self.assertEqual((await get_model("Message").filter(id=msg.id).first()).send_state, "Withheld")

        # WhatsApp to the same number: the opt-out covers every channel of the business.
        wa = await self._queued_text("+14155550341", channel="WhatsApp", name="Order update")
        self.assertFalse(await self._send(wa))

    async def test_start_lets_texts_through_again(self):
        await self._reply("+14155550342", "STOP")
        await self._reply("+14155550342", "START")
        msg = await self._queued_text("+14155550342", name="After START")
        self.assertTrue(await self._send(msg))
        self.assertEqual((await get_model("Message").filter(id=msg.id).first()).send_state, "Sent")


class TestCarrierOptOutIsRecorded(TestCase):
    """A STOP that reached the carrier but never our webhook: the provider refuses the send
    ("Opted Out", Twilio 21610). That used to be a Failed message retried three times; it is
    now Withheld, and the number goes on the suppression list so the next text to it is
    withheld before it is even attempted."""

    async def test_a_provider_opt_out_withholds_and_suppresses_the_number(self):
        from unittest.mock import patch
        Message = get_model("Message")

        class OptedOutProvider:
            async def send_message(self, **kwargs):
                return {"status": "Opted Out", "error_message": "The recipient opted out."}

        msg = (await Message.create(
            name="Reminder", content="See you at 3", delivery_channel="SMS", direction="Outbound",
            message_type="Message", to_number="+14155550350", send_state="Queued",
        ))[0]

        async def deliver_through_provider(this):
            return await this._send_with(OptedOutProvider())

        with patch.object(type(msg), "_deliver", deliver_through_provider):
            await msg.send_now()

        msg = await Message.filter(id=msg.id).first()
        self.assertEqual(msg.send_state, "Withheld", "a carrier opt-out was treated as a failure")
        self.assertEqual(msg.withheld_reason, "The recipient opted out.")
        self.assertIsNone(msg.next_retry_at)
        entry = await get_model("SuppressionList").filter(phone="+14155550350", active=True).first()
        self.assertIsNotNone(entry, "the carrier's opt-out was not recorded")
        self.assertEqual(entry.reason, "Opted out with the carrier (SMS)")

        # The next text to that number is withheld up front.
        nxt = (await Message.create(
            name="Second", content="Hi", delivery_channel="SMS", direction="Outbound",
            message_type="Message", to_number="+14155550350", send_state="Queued",
        ))[0]
        self.assertTrue(await nxt._withhold_reason())
