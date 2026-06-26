"""
Tests for the messaging rails — SMS / WhatsApp folded onto the core `Message` table so a
single timeline (the chatter) holds email + SMS + WhatsApp. There is no separate per-channel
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
            integration_category="Messaging",
            company=cls.company.id,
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
        # A phone message anchored to a host record shows up in that record's chatter.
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

    async def test_cron_flush_sends_queued(self):
        Integration = get_model("Integration")
        await self._queue()
        await self._queue(to="+15559876543")
        with patch.object(Integration, "send_message", _send_ok):
            sent = await get_model("Message").cron_flush()
        self.assertGreaterEqual(sent, 2)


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
        # Threaded onto the matched contact's chatter.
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
