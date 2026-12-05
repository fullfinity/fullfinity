# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""marketing_messaging bridge tests — SMS/WhatsApp steps in automations. There's no new
engine (it composes marketing + campaign_messaging), so these prove the composition: an
automation step's send (Campaign.enqueue_one) routes to the phone path for phone-channel
campaigns, and WhatsApp stays template-only. Runs under the test license flag."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestMarketingMessagingBridge(TestCase):
    async def test_sms_step_routes_to_phone_path(self):
        Campaign = get_model("Campaign")
        Contact = get_model("Contact")
        camp = (await Campaign.create(name="SMS Auto", channel="SMS", sms_body="Hi {{ contact.name }}"))[0]
        c = (await Contact.create(name="Pat", email="pat@mm.io", phone="+15551230000"))[0]
        # The bridge pulls in campaign_messaging, so an SMS step's send takes the phone path.
        # With no provider configured it raises there — proving it did NOT fall to the email path.
        with self.assertRaises(UserError):
            await camp.enqueue_one(c)

    async def test_whatsapp_step_is_template_only(self):
        Campaign = get_model("Campaign")
        Contact = get_model("Contact")
        camp = (await Campaign.create(name="WA Auto", channel="WhatsApp"))[0]
        c = (await Contact.create(name="Sam", email="sam@mm.io", phone="+15551230001"))[0]
        # No approved template and outside the 24h window → the participant is not eligible,
        # so the step safely skips (returns None) rather than sending a non-compliant message.
        self.assertIsNone(await camp.enqueue_one(c))

    async def test_email_step_still_works_alongside(self):
        Campaign = get_model("Campaign")
        Contact = get_model("Contact")
        CampaignRecipient = get_model("CampaignRecipient")
        camp = (await Campaign.create(
            name="Email Auto", channel="Email", from_email="n@a.com",
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi"}}],
        ))[0]
        c = (await Contact.create(name="Lee", email="lee@mm.io"))[0]
        recipient = await camp.enqueue_one(c)
        self.assertIsNotNone(recipient)
        self.assertEqual(recipient.email, "lee@mm.io")


class TestTextReplyCountsAsReply(TestCase):
    """The On Reply trigger for an SMS/WhatsApp send: a text has no In-Reply-To to thread
    on, so a reply is a text that came in from the number the send went to, after it went."""

    async def _automation(self):
        cm = await get_model("ModelRegistry").filter(model="Contact").first()
        return (await get_model("Automation").create(name="Texts", target_model=cm.id))[0]

    async def _recipient(self, number):
        camp = (await get_model("Campaign").create(name="SMS Reply", channel="SMS", sms_body="Hi"))[0]
        contact = (await get_model("Contact").create(name="Texter", phone=number))[0]
        return (await get_model("CampaignRecipient").create(
            campaign=camp.id, contact=contact.id, res_id=contact.id, number=number, state="Sent",
        ))[0]

    async def test_an_inbound_text_from_the_number_is_a_reply(self):
        auto = await self._automation()
        recipient = await self._recipient("+15557770001")
        self.assertFalse(await auto._recipient_replied(recipient))
        await get_model("Message").record_inbound(None, "+15557770001", "Yes please")
        self.assertTrue(await auto._recipient_replied(recipient))

    async def test_a_text_from_someone_else_is_not(self):
        auto = await self._automation()
        recipient = await self._recipient("+15557770002")
        await get_model("Message").record_inbound(None, "+15557770099", "Wrong number")
        self.assertFalse(await auto._recipient_replied(recipient))

    async def test_an_opt_out_keyword_is_not_a_reply(self):
        """STOP is consent being withdrawn, not engagement: counting it as a reply sent the
        On Reply branch's follow-up to exactly the people who had just said stop."""
        auto = await self._automation()
        recipient = await self._recipient("+15557770003")
        for word in ("STOP", "stop.", " Unsubscribe ", "START"):
            await get_model("Message").record_inbound(None, "+15557770003", word)
            self.assertFalse(await auto._recipient_replied(recipient), word)
        await get_model("Message").record_inbound(None, "+15557770003", "Actually, tell me more")
        self.assertTrue(await auto._recipient_replied(recipient), "a real answer after STOP still counts")


class _FakeProvider(TestCase):
    """A messaging provider for the phone channels, so a step's send gets as far as a queued
    Message (nothing is delivered: the send cron is never run)."""

    async def setUp(self):
        from unittest.mock import AsyncMock, patch

        Integration = get_model("Integration")
        module = await get_model("Module").filter(identifier="messaging").first()
        self.integration = (await Integration.create(
            name="Fake SMS", integration_category="Communication", provides=await get_model("Integration").provides_commands("messaging"), module=module.id if module else None,
        ))[0]
        self._patch = patch.object(
            Integration, "messaging_integration_for", new=AsyncMock(return_value=self.integration),
        )
        self._patch.start()

    async def tearDown(self):
        self._patch.stop()

    async def _outbound_to(self, number):
        return await get_model("Message").filter(direction="Outbound", to_number=number).count()


class TestStopEndsTheParticipantsTexts(_FakeProvider):
    """End to end through the automation cron: after a participant texts STOP, the On Reply
    branch does not fire for them and their later SMS steps are not sent — while a
    participant who really answered takes the branch and gets the follow-up."""

    async def test_stop_takes_no_reply_branch_and_ends_later_texts(self):
        import uuid

        Automation = get_model("Automation")
        Contact = get_model("Contact")
        Step = get_model("AutomationStep")
        marker = f"stp{uuid.uuid4().hex[:6]}"
        stopper = (await Contact.create(name=f"{marker}a", email=f"{marker}a@mm.io", phone="+14155550401"))[0]
        answerer = (await Contact.create(name=f"{marker}b", email=f"{marker}b@mm.io", phone="+14155550402"))[0]
        cm = await get_model("ModelRegistry").filter(model="Contact").first()
        auto = (await Automation.create(
            name=f"Texts {marker}", target_model=cm.id, unique_field="email",
            enrol_mode="Scheduled Scan",
            audience_filter={"type": "group", "match": "ALL", "conditions": [
                {"type": "condition", "field": "email", "operator": "contains", "value": marker},
            ]},
        ))[0]
        Campaign = get_model("Campaign")
        intro = (await Campaign.create(name="Intro text", channel="SMS", sms_body="Hi", is_automation=True))[0]
        follow = (await Campaign.create(name="Follow-up text", channel="SMS", sms_body="Still keen?", is_automation=True))[0]
        root = (await Step.create(
            automation=auto.id, name="Intro", step_type="SMS", trigger_type="Beginning",
            campaign=intro.id, interval_number=0,
        ))[0]
        await Step.create(
            automation=auto.id, name="Mark answerers", step_type="Set Field", trigger_type="On Reply",
            parent=root.id, field_to_set="website", field_value="replied", interval_number=0,
        )
        await Step.create(
            automation=auto.id, name="Follow up", step_type="SMS", trigger_type="After Previous",
            parent=root.id, campaign=follow.id, interval_number=0,
        )
        await auto.action_start()
        await Automation.cron_process()   # enrol both, send the intro, schedule the children
        await self.run_jobs()             # each enrolment and due run is its own background job
        self.assertEqual(await self._outbound_to("+14155550401"), 1)
        self.assertEqual(await self._outbound_to("+14155550402"), 1)

        Message = get_model("Message")
        await Message.record_inbound(None, "+14155550401", "STOP")
        await Message.record_inbound(None, "+14155550402", "Yes, interested")
        await Automation.cron_process()   # the On Reply and follow-up steps
        await self.run_jobs()

        self.assertNotEqual((await Contact.filter(id=stopper.id).first()).website, "replied",
                            "STOP is not a reply")
        self.assertEqual((await Contact.filter(id=answerer.id).first()).website, "replied")
        self.assertEqual(await self._outbound_to("+14155550401"), 1, "no text after STOP")
        self.assertEqual(await self._outbound_to("+14155550402"), 2)


class TestAutomationSendsHonourSuppression(_FakeProvider):
    """An automation's SMS/WhatsApp step answers "may we text this number?" with the same
    function a campaign send does — `SuppressionList.suppressed_phones`, through
    `Campaign._address_suppressed` — never a copy of it."""

    async def _contact(self, phone):
        return (await get_model("Contact").create(name=f"Sup {phone}", phone=phone))[0]

    async def test_a_suppressed_number_gets_no_sms_step(self):
        camp = (await get_model("Campaign").create(name="Sup SMS", channel="SMS", sms_body="Hi", is_automation=True))[0]
        kept = await self._contact("+14155550410")
        dropped = await self._contact("+14155550411")
        # Suppressed in another spelling: the stored form is what is compared, as for a campaign.
        await get_model("SuppressionList").suppress_phone("+1 (415) 555-0411")
        self.assertIsNotNone(await camp.enqueue_one(kept))
        self.assertIsNone(await camp.enqueue_one(dropped))
        self.assertEqual(await self._outbound_to("+14155550411"), 0)

    async def test_a_suppressed_number_gets_no_whatsapp_step(self):
        template = (await get_model("WhatsAppTemplate").create(
            display_name="Sup WA", name="sup_wa_2026", status="Approved", body="Hi {{1}}",
        ))[0]
        camp = (await get_model("Campaign").create(
            name="Sup WA", channel="WhatsApp", whatsapp_template=template.id, is_automation=True,
        ))[0]
        kept = await self._contact("+14155550412")
        dropped = await self._contact("+14155550413")
        await get_model("SuppressionList").suppress_phone("+14155550413")
        self.assertIsNotNone(await camp.enqueue_one(kept))
        self.assertIsNone(await camp.enqueue_one(dropped))

    async def test_campaign_and_automation_ask_the_same_function(self):
        from unittest.mock import patch

        SuppressionList = get_model("SuppressionList")
        real = SuppressionList.suppressed_phones
        asked = []

        async def spy(phones):
            asked.append(sorted(phones))
            return await real(phones)

        contact = await self._contact("+14155550414")
        lst = (await get_model("AudienceList").create(name="Sup list"))[0]
        await lst.subscribe(contact)
        camp = (await get_model("Campaign").create(
            name="Sup both", channel="SMS", sms_body="Hi",
            audience_mode="Audience Lists", audience_lists=[["link", lst.id]],
        ))[0]
        with patch.object(SuppressionList, "suppressed_phones", new=spy):
            await camp._resolve_recipients()      # a campaign send
            await camp.enqueue_one(contact)       # an automation step's send
        self.assertEqual(asked, [["+14155550414"], ["+14155550414"]])
