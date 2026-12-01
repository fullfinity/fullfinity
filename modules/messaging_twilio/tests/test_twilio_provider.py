# SPDX-License-Identifier: Apache-2.0
"""
Tests for the Twilio messaging provider: webhook signature verification (Twilio's
URL+sorted-params HMAC-SHA1, accept and reject, per company), webhook event mapping
(status vs inbound), the Messages API send against a mocked Twilio (happy path, a
rejected number, a timeout), channel/sender resolution and credential validation.

    ./fullfinity-server -c config.yaml test --module messaging_twilio
"""

import base64
import hashlib
import hmac
from unittest.mock import patch
from urllib.parse import parse_qsl, urlencode

import httpx

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, as_company, env_ctx
from fullfinity.modules.messaging_twilio.models import twilio_provider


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
            integration_category="Communication",
            provides=await get_model("Integration").provides_commands("messaging"),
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

    async def test_missing_signature_rejected(self):
        integ = await self.get_integration()
        self.assertFalse(await integ.verify_message_webhook_signature(b"MessageSid=SM1", ""))

    async def test_body_changed_after_signing_rejected(self):
        # A genuine signature over one body does not authorize a different body.
        integ = await self.get_integration()
        url = f"{WEBHOOK_BASE}/messaging/webhook/{integ.id}"
        sig = twilio_sign(AUTH_TOKEN, url, {"MessageSid": "SM1", "MessageStatus": "failed"})
        forged = b"MessageSid=SM1&MessageStatus=delivered"
        self.assertFalse(await integ.verify_message_webhook_signature(forged, sig))

    async def test_blank_params_are_signed(self):
        # Inbound messages carry empty fields (FromCity=, ...). Twilio signs them, so they must
        # be kept — dropping them rejected every genuine inbound message carrying one.
        integ = await self.get_integration()
        url = f"{WEBHOOK_BASE}/messaging/webhook/{integ.id}"
        params = {"MessageSid": "SM2", "From": "+15551112222", "Body": "hi", "FromCity": "", "SmsStatus": "received"}
        sig = twilio_sign(AUTH_TOKEN, url, params)
        self.assertTrue(await integ.verify_message_webhook_signature(urlencode(params).encode(), sig))

    async def test_default_port_variant_verifies(self):
        integ = await self.get_integration()
        url = f"https://erp.example.com:443/messaging/webhook/{integ.id}"
        params = {"MessageSid": "SM3", "MessageStatus": "sent"}
        sig = twilio_sign(AUTH_TOKEN, url, params)
        self.assertTrue(await integ.verify_message_webhook_signature(urlencode(params).encode(), sig))

    async def test_no_credentials_cannot_verify(self):
        # Without an Auth Token there is nothing to verify against: the route refuses (401).
        Integration = get_model("Integration")
        bare = await Integration.create(name="Unsigned Twilio", integration_category="Communication", provides=await get_model("Integration").provides_commands("messaging"), module=self.module.id)
        bare = await Integration.filter(id=bare.id).prefetch_related("module").first()
        with self.assertRaises(NotImplementedError):
            await bare.verify_message_webhook_signature(b"MessageSid=SM1", "anything")

    async def test_second_company_callback_verifies_with_its_own_token(self):
        # Credentials are per company. A callback signed by company B's Twilio account must
        # verify with B's token, and settle the request on B — not be refused because the
        # anonymous request resolved to another company's credentials.
        other = await get_model("Company").create(name="Twilio Second Co")
        with as_company(other.id):
            integ_b = await self.get_integration()
            await integ_b.update(
                twilio_account_sid="ACbbbb", twilio_auth_token="other-company-token",
                twilio_webhook_base=WEBHOOK_BASE,
            )
        integ = await self.get_integration()
        url = f"{WEBHOOK_BASE}/messaging/webhook/{integ.id}"
        params = {"AccountSid": "ACbbbb", "MessageSid": "SM4", "MessageStatus": "delivered"}
        sig = twilio_sign("other-company-token", url, params)
        # The enclosing block restores the test's own company afterwards.
        with as_company(self.company.id):
            self.assertTrue(await integ.verify_message_webhook_signature(urlencode(params).encode(), sig))
            self.assertEqual(env_ctx.get().company_id, other.id)


def _mock_twilio(handler):
    """Patch the provider's httpx client so every request is answered by `handler`."""
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    return patch.object(twilio_provider.httpx, "AsyncClient", factory)


class TestTwilioSend(TwilioTestBase):
    async def test_send_sms_posts_to_messages_api(self):
        integ = await self.get_integration()
        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            seen["auth"] = request.headers.get("authorization")
            seen["form"] = dict(parse_qsl(request.content.decode()))
            return httpx.Response(201, json={"sid": "SM123", "status": "queued"})

        with _mock_twilio(handler):
            result = await integ.send_message("+15551230000", "hello")
        self.assertEqual(result["status"], "Sent")
        self.assertEqual(result["provider_message_id"], "SM123")
        self.assertEqual(seen["url"], "https://api.twilio.com/2010-04-01/Accounts/ACxxxx/Messages.json")
        self.assertEqual(seen["auth"], "Basic " + base64.b64encode(f"ACxxxx:{AUTH_TOKEN}".encode()).decode())
        self.assertEqual(seen["form"]["To"], "+15551230000")
        self.assertEqual(seen["form"]["From"], "+14155550100")
        self.assertEqual(seen["form"]["StatusCallback"], f"{WEBHOOK_BASE}/messaging/webhook/{integ.id}")

    async def test_whatsapp_template_sends_content_sid(self):
        integ = await self.get_integration()
        seen = {}

        def handler(request):
            seen["form"] = dict(parse_qsl(request.content.decode()))
            return httpx.Response(201, json={"sid": "SM124"})

        with _mock_twilio(handler):
            result = await integ.send_message(
                "+15551230000", "", channel="WhatsApp", template_name="HX1", template_variables={"1": "Sam"}
            )
        self.assertEqual(result["status"], "Sent")
        self.assertEqual(seen["form"]["From"], "whatsapp:+14155550101")
        self.assertEqual(seen["form"]["To"], "whatsapp:+15551230000")
        self.assertEqual(seen["form"]["ContentSid"], "HX1")
        self.assertNotIn("Body", seen["form"])

    async def test_rejected_number_is_a_readable_failure(self):
        integ = await self.get_integration()

        def handler(request):
            return httpx.Response(400, json={
                "code": 21211, "message": "The 'To' number +1 is not a valid phone number.",
                "more_info": "https://www.twilio.com/docs/errors/21211", "status": 400,
            })

        with _mock_twilio(handler):
            result = await integ.send_message("+1", "hello")
        self.assertEqual(result["status"], "Failed")
        self.assertEqual(result["error_message"], "The recipient's phone number is not a valid number.")
        self.assertNotIn("more_info", result["error_message"])

    async def test_unsubscribed_recipient_is_reported_as_opted_out(self):
        # 21610: the number replied STOP to this sender at the carrier. Not a failure to
        # retry — the provider says "Opted Out", and the message is withheld, not Failed.
        integ = await self.get_integration()

        def handler(request):
            return httpx.Response(400, json={
                "code": 21610, "message": "Attempt to send to unsubscribed recipient",
                "more_info": "https://www.twilio.com/docs/errors/21610", "status": 400,
            })

        with _mock_twilio(handler):
            result = await integ.send_message("+15551230000", "hello")
            self.assertEqual(result["status"], "Opted Out")
            self.assertIn("STOP", result["error_message"])

            msg = (await get_model("Message").queue_message(integ, "+15551230000", "hello"))[0]
            delivered = await msg._deliver_via_provider()
        self.assertTrue(delivered.get("withheld_reason"), "an opt-out must settle as Withheld")
        self.assertNotIn("provider_message_id", delivered)

    async def test_timeout_is_a_failure_not_a_crash(self):
        integ = await self.get_integration()

        def handler(request):
            raise httpx.ReadTimeout("timed out", request=request)

        with _mock_twilio(handler):
            result = await integ.send_message("+15551230000", "hello")
        self.assertEqual(result["status"], "Failed")
        self.assertIn("did not answer in time", result["error_message"])

    async def test_queued_message_sends_with_its_own_companys_account(self):
        # The send queue is flushed by a cron acting for no particular company; a message
        # belonging to company B must go out on B's Twilio account, not on whichever
        # company's credentials the cron's context resolves.
        other = await get_model("Company").create(name="Twilio Sender Co")
        with as_company(other.id):
            integ_b = await self.get_integration()
            await integ_b.update(
                twilio_account_sid="ACsecond", twilio_auth_token="second-token",
                twilio_from_number="+14155550199",
            )
            msg = (await get_model("Message").queue_message(integ_b, "+15550001111", "from B"))[0]
        self.assertEqual(msg.company_id, other.id)
        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            seen["form"] = dict(parse_qsl(request.content.decode()))
            return httpx.Response(201, json={"sid": "SMB1"})

        with _mock_twilio(handler):
            result = await msg._deliver_via_provider()
        self.assertEqual(result["provider_message_id"], "SMB1")
        self.assertIn("/Accounts/ACsecond/", seen["url"])
        self.assertEqual(seen["form"]["From"], "+14155550199")


class TestTwilioWebhookMapping(TwilioTestBase):
    async def test_status_callback(self):
        integ = await self.get_integration()
        result = await integ.process_message_webhook({"MessageSid": "SM9", "MessageStatus": "delivered"})
        self.assertEqual(result["kind"], "status")
        self.assertEqual(result["provider_message_id"], "SM9")
        self.assertEqual(result["status"], "delivered")

    async def test_failed_delivery_maps_error_code(self):
        integ = await self.get_integration()
        result = await integ.process_message_webhook(
            {"MessageSid": "SM8", "MessageStatus": "undelivered", "ErrorCode": "30006"}
        )
        self.assertEqual(result["kind"], "status")
        self.assertEqual(result["error_message"], "The recipient's number is a landline or cannot receive text messages.")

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
            integration_category="Communication",
            provides=await get_model("Integration").provides_commands("messaging"),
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
