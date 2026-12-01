# SPDX-License-Identifier: Apache-2.0
"""
Sender identity on outbound email — who the recipient sees it from.

When no per-user/database mail server is configured, sending falls back to the global
config identity. That identity has to actually be *used*: sending as the author's own
address through a relay authenticated as someone else puts a domain we aren't authorized
for in MAIL FROM, so SPF fails, DMARC can't align, and the mail is rejected or spam-filed.

So an ordinary send goes out as the configured identity carrying the author's name —
`Admin <notifications@example.com>` — with a Reply-To back to the author. A deliberate
override (a campaign's own address) is never rewritten.

Pins the field contract this rests on: `Message.from_email` means "an explicit override"
on an outbound message and is NOT stamped with the author's address; `author` carries that.
"""

import email as email_lib
from unittest.mock import patch

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase

_MISSING = object()

CONFIG_IDENTITY = "notifications@fullfinity.com"


class _FakeSMTP:
    """Stands in for the connected smtplib server, capturing what would be transmitted."""

    def __init__(self):
        self.sent = []

    def sendmail(self, envelope_from, recipients, message):
        self.sent.append((envelope_from, recipients, message))

    def quit(self):
        pass


class SenderIdentityTestBase(TestCase):
    async def setUp(self):
        # A database-level OutgoingMailServer would outrank the config fallback these tests
        # are about; the test DB ships none, but don't depend on that staying true.
        await get_model("OutgoingMailServer").filter().delete()

        User = get_model("User")
        self.user = await User.filter(email__eq="admin@abc.com").first()
        if not self.user:
            vals = {"name": "Admin", "email": "admin@abc.com", "state": "Activated"}
            company = await get_model("Company").filter().first()
            if company:
                vals["default_company"] = company.id
            self.user = (await User.create(**vals))[0]
        await self.user.fetch_related("contact")
        self.author = self.user.contact

        self.set_config("SMTP_SERVER", "smtp.example.com")
        self.set_config("SMTP_PORT", 465)
        self.set_config("SMTP_USERNAME", CONFIG_IDENTITY)
        self.set_config("SMTP_PASSWORD", "secret")
        self.set_config("SMTP_FROM_EMAIL", CONFIG_IDENTITY)
        self.set_config("SMTP_FROM_NAME", "Fullfinity")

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

    async def send(self, **overrides):
        """Drive a real send with the SMTP connection stubbed; return (envelope_from, headers)."""
        from fullfinity.modules.core.models import mail as mail_module

        fake = _FakeSMTP()
        kwargs = dict(
            author=self.author,
            contact_emails=["customer@example.com"],
            subject="Hello",
            body="<p>Hi</p>",
            attachments=[],
            tracking_identifier=None,
            layout="Custom Design",
        )
        kwargs.update(overrides)
        with patch.object(mail_module, "_smtp_connect_and_auth", return_value=fake):
            await get_model("OutgoingMailServer")._send_email_direct(**kwargs)

        envelope_from, _recipients, raw = fake.sent[0]
        return envelope_from, email_lib.message_from_string(raw)


class TestConfigFallbackSenderIdentity(SenderIdentityTestBase):
    async def test_sends_as_configured_identity_with_author_name(self):
        """admin@abc.com sending → From: Admin <notifications@fullfinity.com>."""
        envelope_from, msg = await self.send()
        self.assertEqual(msg["From"], f"Admin <{CONFIG_IDENTITY}>")
        self.assertEqual(envelope_from, CONFIG_IDENTITY)

    async def test_reply_to_returns_to_the_author(self):
        """The shared mailbox sends it; replies still reach the person who wrote it."""
        _envelope_from, msg = await self.send()
        self.assertEqual(msg["Reply-To"], "admin@abc.com")

    async def test_explicit_reply_to_is_not_overwritten(self):
        _envelope_from, msg = await self.send(reply_to="support@fullfinity.com")
        self.assertEqual(msg["Reply-To"], "support@fullfinity.com")

    async def test_authorless_mail_falls_back_to_the_config_name(self):
        """System mail with no author AND no company — the deployment-wide brand name."""
        envelope_from, msg = await self.send(author=None)
        self.assertEqual(msg["From"], f"Fullfinity <{CONFIG_IDENTITY}>")
        self.assertEqual(envelope_from, CONFIG_IDENTITY)
        self.assertIsNone(msg["Reply-To"])

    async def test_authorless_mail_sends_under_the_company_name(self):
        """An invitation or a password reset comes from the BUSINESS, not the platform.

        `SMTP_FROM_NAME` is our own name and is deployment-wide, so leaning on it put
        "Fullfinity" in the From line of a customer's invitation while the branded footer
        directly beneath it named their supplier.
        """
        company = (await get_model("Company").create(name="Northwind Supplies"))[0]
        _envelope_from, msg = await self.send(author=None, company=company)
        self.assertEqual(msg["From"], f"Northwind Supplies <{CONFIG_IDENTITY}>")

    async def test_a_real_author_still_outranks_the_company(self):
        """A person who wrote it is who the recipient is hearing from."""
        company = (await get_model("Company").create(name="Northwind Supplies"))[0]
        _envelope_from, msg = await self.send(company=company)
        self.assertEqual(msg["From"], f"Admin <{CONFIG_IDENTITY}>")

    async def test_an_explicit_from_name_still_wins(self):
        company = (await get_model("Company").create(name="Northwind Supplies"))[0]
        _envelope_from, msg = await self.send(
            author=None, company=company, from_name="Northwind Support"
        )
        self.assertEqual(msg["From"], f"Northwind Support <{CONFIG_IDENTITY}>")

    async def test_blank_identity_sends_as_the_author(self):
        """SMTP_FROM_EMAIL unset = no sending identity declared → unchanged behavior."""
        self.set_config("SMTP_FROM_EMAIL", "")
        envelope_from, msg = await self.send()
        self.assertEqual(msg["From"], "Admin <admin@abc.com>")
        self.assertEqual(envelope_from, "admin@abc.com")


class TestExplicitOverrideIsPreserved(SenderIdentityTestBase):
    async def test_campaign_address_is_never_rewritten(self):
        """A campaign's own sender survives — header AND envelope, so its SPF/DKIM align."""
        envelope_from, msg = await self.send(from_email="news@acme.com", from_name="Acme")
        self.assertEqual(msg["From"], "Acme <news@acme.com>")
        self.assertEqual(envelope_from, "news@acme.com")

    async def test_override_without_a_name_sends_bare(self):
        envelope_from, msg = await self.send(from_email="news@acme.com")
        self.assertEqual(msg["From"], "news@acme.com")
        self.assertEqual(envelope_from, "news@acme.com")


class TestNoServerConfigured(SenderIdentityTestBase):
    async def test_no_server_and_no_config_raises_loudly(self):
        """No mail server record and no config SMTP → a plain user-facing error."""
        self.set_config("SMTP_SERVER", None)
        with self.assertRaises(UserError):
            await self.send()


class TestFromEmailIsOverrideOnly(SenderIdentityTestBase):
    async def test_queue_email_does_not_stamp_the_author_address(self):
        """The author FK carries who wrote it; from_email stays empty for an ordinary send."""
        entry = await get_model("Message").queue_email(
            author=self.user,
            contact_emails=["customer@example.com"],
            subject="Hello",
            body="<p>Hi</p>",
            layout="Branded",
        )
        self.assertFalse(entry.from_email)
        self.assertEqual(entry.author_id, self.author.id)

    async def test_from_display_shows_the_author_for_outbound(self):
        """The From column still reads correctly with from_email empty."""
        entry = await get_model("Message").queue_email(
            author=self.user,
            contact_emails=["customer@example.com"],
            subject="Hello",
            body="<p>Hi</p>",
            layout="Branded",
        )
        self.assertEqual(entry.from_display, "Admin")

    async def test_from_display_shows_the_external_sender_for_inbound(self):
        """Inbound keeps the real address — such a sender often has no Contact at all."""
        entry = (await get_model("Message").create(
            content="Reply from a customer",
            name="Re: Hello",
            from_email="customer@example.com",
            message_type="Message",
        ))[0]
        self.assertEqual(entry.from_display, "customer@example.com")


class TestSendingThroughANamedMailbox(SenderIdentityTestBase):
    """A send that names its mailbox leaves from it — not from the company's or the shared server."""

    async def _servers(self):
        Server = get_model("OutgoingMailServer")
        shared = (await Server.create(name="Shared", server="smtp.shared.example", port=465,
                                      username="team@shared.example", password="x"))[0]
        personal = (await Server.create(name="Founder", server="smtp.personal.example", port=465,
                                        username="founder@personal.example", password="y"))[0]
        return shared, personal

    async def test_a_named_mailbox_outranks_the_usual_resolution(self):
        shared, personal = await self._servers()
        envelope_from, msg = await self.send(author=None, mail_server=personal)
        self.assertEqual(envelope_from, "founder@personal.example")
        envelope_from, _msg = await self.send(author=None)
        self.assertEqual(envelope_from, "team@shared.example")  # unnamed: the usual choice

    async def test_a_queued_message_keeps_its_mailbox_through_delivery(self):
        from fullfinity.modules.core.models import mail as mail_module

        _shared, personal = await self._servers()
        message = await get_model("Message").queue_email(
            author=None, contact_emails=["writer@example.com"], subject="Hello", body="<p>Hi</p>",
            layout="Personal", mail_server=personal, list_unsubscribe="https://example.com/u/abc")
        self.assertEqual(message.mail_server_id, personal.id)
        fake = _FakeSMTP()
        with patch.object(mail_module, "_smtp_connect_and_auth", return_value=fake):
            await message.send_now()
        envelope_from, _recipients, raw = fake.sent[0]
        self.assertEqual(envelope_from, "founder@personal.example")
        self.assertIn("https://example.com/u/abc", email_lib.message_from_string(raw)["List-Unsubscribe"])
