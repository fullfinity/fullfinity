# SPDX-License-Identifier: Apache-2.0
"""
Tests for the messaging rails — SMS / WhatsApp folded onto the core `Message` table so a
single timeline (the collaboration) holds email + SMS + WhatsApp. There is no separate per-channel
store: a sent/received phone message IS a `Message` row, threaded by model + document.

Network-free: the provider's send_message is faked, so this exercises the queue → send →
retry → delivery-status lifecycle and inbound threading without any external API.

    ./fullfinity-server -c config.yaml -db testdb test --module messaging
"""

from unittest.mock import patch

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


async def _send_ok(self, to, body, channel="SMS", media_url=None, from_number=None,
                   template_name=None, template_variables=None):
    return {"provider_message_id": "SM_TEST_1", "status": "Sent", "error_message": None}


async def _send_fail(self, to, body, channel="SMS", media_url=None, from_number=None,
                     template_name=None, template_variables=None):
    raise RuntimeError("provider rejected")


class MessagingTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        Integration = get_model("Integration")
        Module = get_model("Module")

        cls.company = await Company.create(name="Messaging Test Co")
        cls.module = await Module.filter(identifier="messaging").first()
        cls.integration = await Integration.create(
            name="Test SMS Gateway",
            integration_category="Communication",
            provides=await get_model("Integration").provides_commands("messaging"),
            module=cls.module.id if cls.module else None,
        )

    async def _queue(self, **kw):
        Message = get_model("Message")
        return await Message.queue_message(
            self.integration, kw.pop("to", "+15551234567"), kw.pop("body", "Hello"), **kw,
        )


class TestQueueAndSend(MessagingTestBase):
    async def test_queue_creates_pending(self):
        msg = await self._queue()
        self.assertEqual(msg.send_state, "Queued")
        self.assertEqual(msg.direction, "Outbound")
        self.assertEqual(msg.delivery_channel, "SMS")
        self.assertEqual(msg.to_number, "+15551234567")

    async def test_queue_threads_onto_record(self):
        # A phone message anchored to a host record shows up in that record's collaboration.
        msg = await self._queue(model="SaleOrder", document=42)
        fresh = await get_model("Message").filter(id=msg.id).first()
        self.assertEqual(fresh.model, "SaleOrder")
        self.assertEqual(fresh.document, 42)

    async def test_send_now_marks_sent(self):
        Integration = get_model("Integration")
        msg = await self._queue()
        with patch.object(Integration, "send_message", _send_ok):
            await msg.send_now()
        fresh = await get_model("Message").filter(id=msg.id).first()
        self.assertEqual(fresh.send_state, "Sent")
        self.assertEqual(fresh.provider_message_id, "SM_TEST_1")
        self.assertIsNotNone(fresh.sent_at)

    async def test_send_failure_schedules_retry(self):
        Integration = get_model("Integration")
        msg = await self._queue()
        with patch.object(Integration, "send_message", _send_fail):
            await msg.send_now()
        fresh = await get_model("Message").filter(id=msg.id).first()
        self.assertEqual(fresh.send_state, "Failed")
        self.assertEqual(fresh.retry_count, 1)
        self.assertIsNotNone(fresh.next_retry_at)

    async def test_queued_messages_are_sent_by_their_jobs(self):
        Integration = get_model("Integration")
        a = await self._queue()
        b = await self._queue(to="+15559876543")
        with patch.object(Integration, "send_message", _send_ok):
            await self.run_jobs()
        states = {m.send_state for m in await get_model("Message").filter(id__in=[a.id, b.id]).all()}
        self.assertEqual(states, {"Sent"})


class TestStatusAndInbound(MessagingTestBase):
    async def test_apply_status_transitions(self):
        msg = await self._queue()
        await msg.apply_status("delivered")
        fresh = await get_model("Message").filter(id=msg.id).first()
        self.assertEqual(fresh.send_state, "Delivered")
        self.assertIsNotNone(fresh.delivered_at)

    async def test_record_inbound_threads_onto_contact(self):
        Contact = get_model("Contact")
        Message = get_model("Message")
        c = await Contact.create(name="Inbound Cust", phone="+15551112222")
        inbound = await Message.record_inbound(
            self.integration, from_number="+15551112222", body="reply", channel="SMS",
            provider_message_id="SM_IN_1",
        )
        self.assertEqual(inbound.direction, "Inbound")
        self.assertEqual(inbound.send_state, "Received")
        self.assertEqual(inbound.content, "reply")
        # Threaded onto the matched contact's collaboration.
        self.assertEqual(inbound.model, "Contact")
        self.assertEqual(inbound.document, c.id)


class TestWhatsAppWindow(MessagingTestBase):
    async def test_window_opens_on_inbound_whatsapp(self):
        Contact = get_model("Contact")
        Message = get_model("Message")
        c = await Contact.create(name="WA Cust", phone="+15553334444")
        # No inbound yet -> window closed.
        self.assertFalse(await Message.whatsapp_window_open(c.id))
        await Message.record_inbound(
            self.integration, from_number="+15553334444", body="hi", channel="WhatsApp",
        )
        # Inbound WhatsApp within 24h -> free-form window now open.
        self.assertTrue(await Message.whatsapp_window_open(c.id))


class TestBaseHooks(MessagingTestBase):
    async def test_base_integration_not_messaging(self):
        # A plain integration with no provider reports no messaging support.
        self.assertFalse(await self.integration.supports_messaging())
        self.assertEqual(await self.integration.messaging_channels(), [])


class _WebhookRequest:
    """Stand-in for the provider's POST: what the webhook route reads (body + headers)."""

    def __init__(self, body: bytes, headers=None):
        self._body = body
        self.headers = dict(headers or {})

    async def body(self):
        return self._body


async def _forged_inbound(self, payload, headers=None):
    # What a provider's parser returns for an inbound message — the forgery's payload.
    return {"kind": "inbound", "from_number": payload.get("From"), "body": payload.get("Body"),
            "channel": "SMS", "provider_message_id": payload.get("MessageSid")}


async def _cannot_verify(self, body, signature, headers=None):
    # A provider missing a setting it needs to verify (Twilio without its Webhook Base URL).
    raise NotImplementedError


async def _verified(self, body, signature, headers=None):
    return True


class TestWebhookFailsClosed(MessagingTestBase):
    """The webhook files inbound messages AS the contact owning the `From` number and moves
    delivery statuses. An integration that cannot verify a callback must REFUSE it — it used to
    log and accept, so anyone who knew an integration id could forge both."""

    def _ctrl(self):
        from fullfinity.modules.messaging.routes.webhook import MessagingWebhookController
        return MessagingWebhookController()

    async def test_unverifiable_callback_is_refused_and_files_nothing(self):
        Integration = get_model("Integration")
        Contact = get_model("Contact")
        Message = get_model("Message")
        victim = await Contact.create(name="Real Customer", phone="+15557770000")
        body = b"From=%2B15557770000&Body=send+me+the+invoice&MessageSid=SM_FORGED_1"
        with patch.object(Integration, "verify_message_webhook_signature", _cannot_verify), \
             patch.object(Integration, "process_message_webhook", _forged_inbound):
            resp = await self._ctrl().handle_webhook(_WebhookRequest(body), self.integration.id)
        self.assertEqual(resp.status_code, 401)
        self.assertIsNone(await Message.filter(provider_message_id="SM_FORGED_1").first())
        self.assertIsNone(await Message.filter(model="Contact", document=victim.id, direction="Inbound").first())

    async def test_base_integration_without_verification_is_refused(self):
        # No override at all — the base hook raises NotImplementedError.
        resp = await self._ctrl().handle_webhook(_WebhookRequest(b"{}"), self.integration.id)
        self.assertEqual(resp.status_code, 401)

    async def test_verified_callback_is_processed(self):
        Integration = get_model("Integration")
        Message = get_model("Message")
        await get_model("Contact").create(name="Verified Sender", phone="+15557771111")
        body = b"From=%2B15557771111&Body=hello&MessageSid=SM_REAL_1"
        with patch.object(Integration, "verify_message_webhook_signature", _verified), \
             patch.object(Integration, "process_message_webhook", _forged_inbound):
            resp = await self._ctrl().handle_webhook(_WebhookRequest(body), self.integration.id)
        self.assertEqual(resp.status_code, 200)
        self.assertIsNotNone(await Message.filter(provider_message_id="SM_REAL_1").first())
