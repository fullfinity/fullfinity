# SPDX-License-Identifier: Apache-2.0
"""
Email send tests — email is queued on the unified `Message` table (send_state="Queued"),
not a separate EmailQueue. Covers:
- queue_email creating a pending email Message
- recipients / tracking / scheduling storage
- defaults (retries, branding, signature)
- tracking-pixel / link-wrap / signature transforms (applied at send, not stored)
- manual retry
- one background job per message, and the safety-net cron (cron_flush)
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, InternalError, UserError
from fullfinity.engine.context import env_ctx
from fullfinity.engine.utils import utc_now


_MISSING = object()


class EmailQueueTestBase(TestCase):
    """Shared setup: every email test needs an author user."""

    async def setUp(self):
        self.author = await self.ensure_admin_user()

    def set_config(self, key, value):
        """Temporarily override a global config key, restored after the test."""
        from fullfinity.engine import config

        original = config.GLOBAL_CONFIG.get(key, _MISSING)
        config.GLOBAL_CONFIG[key] = value

        def restore():
            if original is _MISSING:
                config.GLOBAL_CONFIG.pop(key, None)
            else:
                config.GLOBAL_CONFIG[key] = original

        self.addCleanup(restore)


class TestEmailQueueCreation(EmailQueueTestBase):
    async def test_queue_email_creates_queued_message(self):
        """queue_email creates a Message in send_state=Queued on the Email channel."""
        Message = get_model("Message")
        entry = await Message.queue_email(
            author=self.author,
            contact_emails=["test@example.com"],
            subject="Test Subject",
            body="<p>Test body</p>",
            layout="Branded",
        )
        self.assertIsNotNone(entry)
        self.assertEqual(entry.send_state, "Queued")
        self.assertEqual(entry.delivery_channel, "Email")
        self.assertEqual(entry.direction, "Outbound")

    async def test_a_plain_text_body_is_sent_as_paragraphs_with_its_links(self):
        # Delivery sends HTML: plain text with blank lines between paragraphs arrived as one
        # run-on block with a bare, unclickable link.
        entry = await get_model("Message").queue_email(
            author=self.author, contact_emails=["test@example.com"], subject="Back",
            body="Your server is responding again.\n\nYour page: https://example.com/s?a=1&b=2.",
            layout="Branded",
        )
        self.assertEqual(
            entry.content,
            "<p>Your server is responding again.</p><p>Your page: "
            '<a href="https://example.com/s?a=1&amp;b=2">https://example.com/s?a=1&amp;b=2</a>.</p>',
        )

    async def test_an_html_body_is_left_as_written(self):
        body = '<p>Hi,</p>\n\n<p>See <a href="https://example.com">this</a>.</p>'
        entry = await get_model("Message").queue_email(
            author=self.author, contact_emails=["test@example.com"], subject="Hi", body=body,
            layout="Branded",
        )
        self.assertEqual(entry.content, body)

    async def test_queue_email_stores_recipients(self):
        Message = get_model("Message")
        entry = await Message.queue_email(
            author=self.author,
            contact_emails=["a@test.com", "b@test.com"],
            subject="Multi Recipient",
            body="<p>Hello</p>",
            layout="Branded",
        )
        import json

        recipients = json.loads(entry.recipients) if isinstance(entry.recipients, str) else entry.recipients
        self.assertEqual(len(recipients), 2)
        self.assertIn("a@test.com", recipients)

    async def test_queue_email_with_tracking(self):
        Message = get_model("Message")
        entry = await Message.queue_email(
            author=self.author,
            contact_emails=["tracked@test.com"],
            subject="Tracked Email",
            body="<p>Tracked content</p>",
            tracking_identifier="track-123",
            layout="Branded",
        )
        self.assertEqual(entry.tracking_identifier, "track-123")

    async def test_queue_email_scheduled(self):
        Message = get_model("Message")
        from datetime import datetime, timedelta

        future_time = utc_now() + timedelta(hours=1)
        entry = await Message.queue_email(
            author=self.author,
            contact_emails=["scheduled@test.com"],
            subject="Scheduled Email",
            body="<p>Future delivery</p>",
            scheduled_at=future_time,
            layout="Branded",
        )
        self.assertIsNotNone(entry.scheduled_at)


class TestEmailQueueDefaults(EmailQueueTestBase):
    async def test_default_max_retries(self):
        Message = get_model("Message")
        entry = await Message.queue_email(
            author=self.author,
            contact_emails=["default@test.com"],
            subject="Defaults Test",
            body="<p>Test</p>",
            layout="Branded",
        )
        self.assertEqual(entry.max_retries, 3)
        self.assertEqual(entry.retry_count, 0)

    async def test_layout_is_stored(self):
        Message = get_model("Message")
        for layout in ("Personal", "Branded", "Custom Design"):
            entry = await Message.queue_email(
                author=self.author,
                contact_emails=["layout@test.com"],
                subject="Layout Test",
                body="<p>Test</p>",
                layout=layout,
            )
            self.assertEqual(entry.email_layout, layout)

    async def test_layout_has_no_default(self):
        """Whether an email reads as a person or as the business is the producer's call —
        a default is how a typed reply came to be framed like a newsletter."""
        with self.assertRaises(TypeError):
            await get_model("Message").queue_email(
                author=self.author, contact_emails=["x@test.com"], subject="S", body="<p>B</p>",
            )

    async def test_an_unknown_layout_is_refused(self):
        with self.assertRaises(InternalError):
            await get_model("Message").queue_email(
                author=self.author, contact_emails=["x@test.com"], subject="S", body="<p>B</p>",
                layout="Fancy",
            )


class TestEmailQueueTracking(EmailQueueTestBase):
    async def test_tracking_pixel_insertion(self):
        Message = get_model("Message")
        self.set_config("BASE_URL", "https://app.test.fullfinity")
        entry = await Message.queue_email(
            author=self.author,
            contact_emails=["pixel@test.com"],
            subject="Pixel Test",
            body="<p>Track me</p>",
            tracking_identifier="pixel-test-123",
            layout="Branded",
        )
        result = await entry._add_tracking_pixel("<p>Track me</p>")
        self.assertIn("pixel-test-123", result)
        self.assertIn("track/open", result)

    async def test_link_wrapping(self):
        Message = get_model("Message")
        self.set_config("BASE_URL", "https://app.test.fullfinity")
        entry = await Message.queue_email(
            author=self.author,
            contact_emails=["links@test.com"],
            subject="Links Test",
            body='<a href="https://example.com">Click</a>',
            tracking_identifier="link-test-123",
            layout="Branded",
        )
        result = await entry._wrap_links_for_tracking('<a href="https://example.com">Click</a>')
        self.assertIn("track/click", result)

    async def test_signature_insertion(self):
        Message = get_model("Message")
        entry = await Message.queue_email(
            author=self.author,
            contact_emails=["sig@test.com"],
            subject="Sig Test",
            body="<p>Hello</p>",
            layout="Branded",
        )
        result = entry._insert_signature("<p>Hello</p>", "<p>-- John Doe</p>")
        self.assertIn("John Doe", result)


class TestEmailQueueRetry(EmailQueueTestBase):
    async def test_action_retry_resets_state(self):
        Message = get_model("Message")
        entry = await Message.queue_email(
            author=self.author,
            contact_emails=["retry@test.com"],
            subject="Retry Test",
            body="<p>Test</p>",
            layout="Branded",
        )
        await entry.update(send_state="Failed", retry_count=3, error_message="SMTP error")
        await entry.action_retry()
        self.assertEqual(entry.send_state, "Queued")
        self.assertEqual(entry.retry_count, 0)


class TestEmailQueueCron(EmailQueueTestBase):
    async def test_cron_flush_runs(self):
        """The safety-net cron runs without pending rows (no SMTP needed)."""
        Message = get_model("Message")
        await Message.cron_flush()

    async def _queue(self, subject):
        return await get_model("Message").queue_email(
            author=self.author, contact_emails=["queue@example.com"], subject=subject,
            body="<p>Body</p>", layout="Branded")

    async def test_each_message_is_its_own_job_and_a_sent_one_is_never_sent_again(self):
        """The old send cron worked through 100 messages in one transaction: a crash part-way
        rolled back the Sent marks of messages already sent, and the next run sent them again."""
        from unittest.mock import patch

        Message = get_model("Message")
        delivered = []

        async def _deliver(self):
            delivered.append(self.id)
            if self.name == "Second":
                raise RuntimeError("SMTP said no")
            return {}

        # Only this test's sends: other modules' fixtures queue messages of their own.
        await get_model("BackgroundJob").flush()
        await env_ctx.get().conn.execute("DELETE FROM backgroundjob WHERE state IN ('Queued', 'Running')")
        first, second = await self._queue("First"), await self._queue("Second")
        jobs = await get_model("BackgroundJob").filter(model_name="Message",
                                                       record_ref__in=[first.id, second.id]).count()
        self.assertEqual(jobs, 2, "a queued message did not queue its own send")
        with patch.object(Message, "_deliver", _deliver):
            await self.run_jobs()
            self.assertEqual((await Message.filter(id=first.id).first()).send_state, "Sent")
            failed = await Message.filter(id=second.id).first()
            self.assertEqual((failed.send_state, failed.retry_count), ("Failed", 1))
            self.assertIsNotNone(failed.next_retry_at)

            # Nothing left without a job: the retry is already queued for its time.
            self.assertEqual(await Message.cron_flush(), 0)
            await self.run_jobs()
        self.assertEqual(delivered, [first.id, second.id], "a message was sent twice")

    async def test_a_send_that_runs_out_of_retries_stops(self):
        from fullfinity.modules.core.models._outbound_delivery import failure_vals

        self.assertIsNotNone(failure_vals(0, 3)["next_retry_at"])
        self.assertIsNotNone(failure_vals(1, 3)["next_retry_at"])
        self.assertIsNone(failure_vals(2, 3)["next_retry_at"], "a third failure was retried")
        self.assertIsNone(failure_vals(0, 1)["next_retry_at"], "max_retries=1 still retried")
