# SPDX-License-Identifier: Apache-2.0
"""`queue_email(from_name=…)` names the sender of that one email.

A module's notices (a store's decisions and receipts) speak for a service, not a person or the
company, and a company name with a comma ("Acme, Inc.") is shown by several mail clients as
"Inc.". The message row always had `from_name` and delivery always honoured it; the queueing API
could not set it (fullfinity#288).

Run: ./fullfinity-server -c config.yaml test --module core -k queue_email_sender_name
"""
import email as email_lib
from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

SMTP_STUB = {
    "server": "smtp.example.com", "port": 465, "username": "relay@example.com",
    "password": "x", "use_ssl": True, "auth_type": "Password", "record": None,
    "from_email": "relay@example.com", "from_name": "Relay",
}


class _FakeSMTP:
    def __init__(self):
        self.sent = []

    def sendmail(self, envelope_from, recipients, message):
        self.sent.append((envelope_from, recipients, message))

    def quit(self):
        pass


class TestQueueEmailSenderName(TestCase):
    async def _deliver(self, msg):
        from fullfinity.modules.core.models import mail as mail_module

        async def _no_link(_self):
            return None

        fake = _FakeSMTP()
        with patch.object(type(msg), "_resolve_portal_link", _no_link), \
                patch.object(mail_module, "_smtp_connect_and_auth", return_value=fake), \
                patch.object(mail_module.OutgoingMailServer, "_get_smtp_config", return_value=SMTP_STUB):
            await msg.send_now()
        self.assertTrue(fake.sent, "the email was never transmitted")
        return email_lib.message_from_string(fake.sent[0][2])

    async def test_the_named_sender_is_who_the_email_is_from(self):
        (msg,) = await get_model("Message").queue_email(
            author=None, contact_emails=["buyer@example.com"], subject="Your receipt",
            body="<p>Thank you.</p>", layout="Branded", from_name="Acme Store")
        self.assertEqual(msg.from_name, "Acme Store")
        sent = await self._deliver(msg)
        self.assertEqual(email_lib.utils.parseaddr(sent["From"]), ("Acme Store", "relay@example.com"))

    async def test_without_a_name_the_usual_sender_stands(self):
        """No name given: delivery chooses as before (here, with no author or company on the
        message, the mail server's own name)."""
        (msg,) = await get_model("Message").queue_email(
            author=None, contact_emails=["buyer@example.com"], subject="Your receipt",
            body="<p>Thank you.</p>", layout="Branded")
        self.assertFalse(msg.from_name)
        sent = await self._deliver(msg)
        self.assertEqual(email_lib.utils.parseaddr(sent["From"]), ("Relay", "relay@example.com"))
