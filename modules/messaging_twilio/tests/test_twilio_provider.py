"""
Tests for the Twilio messaging provider — the network-free surface: webhook signature
verification (Twilio's URL+sorted-params HMAC-SHA1), webhook event mapping (status vs
inbound), channel/sender resolution, and credential validation. The HTTP send path is
out of scope here.

    ./fullfinity-server -c config.yaml -db testdb test --module messaging_twilio
"""

import base64
import hashlib
import hmac

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


AUTH_TOKEN = "test_auth_token_123"
WEBHOOK_BASE = "https://erp.example.com"


def twilio_sign(token, url, params):
    """Reproduce Twilio's X-Twilio-Signature for the assertions."""
    signed = url + "".join(f"{k}{params[k]}" for k in sorted(params))
    return base64.b64encode(hmac.new(token.encode(), signed.encode("utf-8"), hashlib.sha1).digest()).decode()


class TwilioTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        Integration = get_model("Integration")
        Module = get_model("Module")

        cls.company = await Company.create(name="Twilio Test Co")
        cls.module = await Module.filter(identifier="messaging_twilio").first()
        assert cls.module is not None, "messaging_twilio must be installed for these tests"
        cls.integration = await Integration.create(
            name="Twilio Test Gateway",
            integration_category="Messaging",
            company=cls.company.id,
            module=cls.module.id,
        )
        await cls.integration.update(
            twilio_account_sid="ACxxxx",
            twilio_auth_token=AUTH_TOKEN,
            twilio_from_number="+14155550100",
            twilio_whatsapp_from="+14155550101",
            twilio_webhook_base=WEBHOOK_BASE,
        )

    async def get_integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestTwilioWebhookSignature(TwilioTestBase):
    async def test_valid_signature(self):
        integ = await self.get_integration()
        url = f"{WEBHOOK_BASE}/messaging/webhook/{integ.id}"
        body = b"MessageSid=SM1&MessageStatus=delivered"
        params = {"MessageSid": "SM1", "MessageStatus": "delivered"}
        sig = twilio_sign(AUTH_TOKEN, url, params)
        self.assertTrue(await integ.verify_message_webhook_signature(body, sig))

    async def test_tampered_signature_rejected(self):
        integ = await self.get_integration()
        body = b"MessageSid=SM1&MessageStatus=delivered"
        self.assertFalse(await integ.verify_message_webhook_signature(body, "bogus"))


class TestTwilioWebhookMapping(TwilioTestBase):
    async def test_status_callback(self):
        integ = await self.get_integration()
        result = await integ.process_message_webhook({"MessageSid": "SM9", "MessageStatus": "delivered"})
        self.assertEqual(result["kind"], "status")
        self.assertEqual(result["provider_message_id"], "SM9")
        self.assertEqual(result["status"], "delivered")

    async def test_inbound_sms(self):
        integ = await self.get_integration()
        result = await integ.process_message_webhook({"MessageSid": "SM10", "From": "+15551112222", "Body": "hi"})
        self.assertEqual(result["kind"], "inbound")
        self.assertEqual(result["channel"], "SMS")
        self.assertEqual(result["from_number"], "+15551112222")
        self.assertEqual(result["body"], "hi")

    async def test_inbound_whatsapp_strips_prefix(self):
        integ = await self.get_integration()
        result = await integ.process_message_webhook({"MessageSid": "SM11", "From": "whatsapp:+15553334444", "Body": "yo"})
        self.assertEqual(result["channel"], "WhatsApp")
        self.assertEqual(result["from_number"], "+15553334444")


class TestTwilioCapabilities(TwilioTestBase):
    async def test_supports_messaging(self):
        integ = await self.get_integration()
        self.assertTrue(await integ.supports_messaging())

    async def test_channels_include_whatsapp_when_configured(self):
        integ = await self.get_integration()
        channels = await integ.messaging_channels()
        self.assertIn("SMS", channels)
        self.assertIn("WhatsApp", channels)

    async def test_enable_requires_credentials(self):
        Integration = get_model("Integration")
        bare = await Integration.create(
            name="Bare Twilio",
            integration_category="Messaging",
            company=self.company.id,
            module=self.module.id,
        )
        bare = await Integration.filter(id=bare.id).prefetch_related("module").first()
        with self.assertRaises(UserError):
            await bare.enable_integration()


class TestTwilioComposer(TwilioTestBase):
    async def test_available_channels_and_compose_send(self):
        Integration = get_model("Integration")
        Message = get_model("Message")
        integ = await self.get_integration()
        await integ.enable_integration()

        channels = await Integration.available_messaging_channels()
        self.assertIn("SMS", channels)
        self.assertIn("WhatsApp", channels)

        resolved = await Integration.messaging_integration_for("SMS")
        self.assertIsNotNone(resolved)

        res = await Message.compose_send("SMS", "+15551230000", "hi from composer")
        self.assertTrue(res["ok"])
        msg = await Message.filter(id=res["id"]).first()
        self.assertEqual(msg.send_state, "Queued")
        self.assertEqual(msg.delivery_channel, "SMS")


class TestWhatsAppTemplates(TwilioTestBase):
    async def _enabled(self):
        integ = await self.get_integration()
        await integ.enable_integration()
        return integ

    async def test_template_render(self):
        WhatsAppTemplate = get_model("WhatsAppTemplate")
        tpl = await WhatsAppTemplate.create(
            display_name="Receipt", name="receipt", body="Hi {{1}}, total {{2}}",
            variable_count=2, status="Approved", integration=self.integration.id,
            provider_content_sid="HX1", company=self.company.id,
        )
        self.assertEqual(tpl.render({"1": "Sam", "2": "$10"}), "Hi Sam, total $10")

    async def test_window_closed_requires_template(self):
        await self._enabled()
        Contact = get_model("Contact")
        Message = get_model("Message")
        c = await Contact.create(name="WA Cust", phone="+15557770000")
        self.assertFalse(await Message.whatsapp_window_open(c.id))
        with self.assertRaises(UserError):
            await Message.compose_send("WhatsApp", "", "free text", contact_id=c.id)

    async def test_window_opens_after_inbound(self):
        Contact = get_model("Contact")
        Message = get_model("Message")
        c = await Contact.create(name="WA Cust2", phone="+15557771111")
        await Message.record_inbound(
            await self.get_integration(), from_number="+15557771111", body="hi", channel="WhatsApp"
        )
        self.assertTrue(await Message.whatsapp_window_open(c.id))

    async def test_compose_send_with_template(self):
        await self._enabled()
        WhatsAppTemplate = get_model("WhatsAppTemplate")
        Message = get_model("Message")
        Contact = get_model("Contact")
        c = await Contact.create(name="WA Cust3", phone="+15557772222")
        tpl = await WhatsAppTemplate.create(
            display_name="R", name="r", body="Hi {{1}}", variable_count=1, status="Approved",
            integration=self.integration.id, provider_content_sid="HX9", company=self.company.id,
        )
        res = await Message.compose_send(
            "WhatsApp", "", "", contact_id=c.id, template_id=tpl.id, template_variables={"1": "Sam"}
        )
        self.assertTrue(res["ok"])
        msg = await Message.filter(id=res["id"]).first()
        self.assertEqual(msg.template_name, "HX9")
        self.assertEqual(msg.delivery_channel, "WhatsApp")
