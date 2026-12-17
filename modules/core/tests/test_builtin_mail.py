# SPDX-License-Identifier: Apache-2.0
"""Built-in sending: a Cloud workspace's email works before anyone connects a mailbox.

Only in SaaS mode with the service configured, and only when the workspace has no outgoing server
of its own. It sends as noreply@<workspace host> under the company's name, keeps a campaign's own
address as the Reply-To, tags the message with the workspace, and meters a daily allowance the
control plane pushes (0 = paused).

Run: ./fullfinity-server -c config.yaml test --module core -k test_builtin_mail
"""
import importlib
from email import message_from_bytes
from unittest import mock

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.testing import TestCase
from fullfinity.engine.workspace import MAIL_DAILY_CAP_PARAM, MAIL_INTERNAL_ONLY_PARAM

_CONFIG = {"FULLFINITY_SAAS": True, "SES_ACCESS_KEY_ID": "AKIA-test", "SES_REGION": "eu-west-1"}


class TestBuiltinMail(TestCase):
    async def setUp(self):
        await super().setUp()
        self.Server = get_model("OutgoingMailServer")
        # The module exactly as mail.py's relative import loads it.
        self.builtin = importlib.import_module("fullfinity.modules.core.models._builtin_mail")
        await self.Server.filter().delete()   # no mailbox of its own
        self.sent = []

        async def capture(raw, from_address, recipients):
            self.sent.append((message_from_bytes(raw), from_address, recipients))
            return "ses-1"

        real_get_config = self.builtin.get_config
        patches = [
            mock.patch.object(self.builtin, "get_config", lambda k, d=None: _CONFIG.get(k, real_get_config(k, d))),
            mock.patch.object(self.builtin, "saas_mode", lambda: True),
            mock.patch.object(self.builtin, "get_app_config", mock.AsyncMock(return_value="https://acme.fullfinity.cloud")),
            mock.patch.object(self.builtin, "send_raw", capture),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    async def _send(self, **kwargs):
        await self.Server._send_email_direct(
            author=None, contact_emails=["customer@example.test"], subject="Your quote",
            body="<p>Hello</p>", attachments=[], tracking_identifier=None, layout="Personal", **kwargs)

    async def test_sends_as_the_workspace_with_a_campaigns_address_as_reply_to(self):
        await set_param(MAIL_DAILY_CAP_PARAM, "100")
        await self._send(from_email="news@acme.com", from_name="Acme News")
        [(msg, sender, recipients)] = self.sent
        self.assertEqual(sender, "Acme News <mail@acme.fullfinity.cloud>")
        self.assertEqual(msg["From"], sender)
        self.assertEqual(msg["Reply-To"], "news@acme.com")
        self.assertEqual(recipients, ["customer@example.test"])

    async def test_a_workspaces_invitation_is_sent_under_its_company_name(self):
        """The owner of a new Cloud workspace saw its invitation come from "mail" — the bare
        address's local part — instead of the company: mail nobody signed is named after the
        company that sends it."""
        from fullfinity.engine.licensing.pushed import make_workspace_owner
        await set_param(MAIL_DAILY_CAP_PARAM, "100")
        company = await get_model("Company").filter(id=1).first()
        await company.update(name="My Company")
        await make_workspace_owner("Rajith", "owner@helplane.example", "Helplane",
                                   "https://acme.fullfinity.cloud")
        queued = await get_model("Message").filter(
            delivery_channel="Email", direction="Outbound").order_by("id DESC").first()
        await queued.send_now()
        [(msg, sender, _recipients)] = self.sent
        self.assertEqual(msg["From"], "Helplane <mail@acme.fullfinity.cloud>")
        # What SES is given as the sender: it writes it over the message's From line, so it is
        # the whole header, name included — a bare address arrived as "mail" (fullfinity/fullfinity#474).
        self.assertEqual(sender, msg["From"])

    async def test_the_daily_allowance_is_metered_and_zero_means_paused(self):
        await set_param(MAIL_DAILY_CAP_PARAM, "1")
        # The shared store's own rate limiter answers: the first email fits today, the second not.
        store_class = type(self.env.valstore("core"))
        with mock.patch.object(store_class, "hit", mock.AsyncMock(side_effect=[False, True])):
            await self._send()
            with self.assertRaises(UserError) as caught:
                await self._send()
        self.assertIn("for today", str(caught.exception))
        await set_param(MAIL_DAILY_CAP_PARAM, "0")
        with self.assertRaises(UserError) as caught:
            await self._send()
        self.assertIn("paused", str(caught.exception))
        self.assertEqual(len(self.sent), 1)

    async def test_a_trial_sends_only_to_its_own_internal_users(self):
        """A trial is what a sender of spam signs up for: its built-in email reaches the workspace's
        own staff and nobody else. A portal login is not staff, so adding outside addresses as
        portal users does not get around it; the subscription lifts it."""
        await set_param(MAIL_DAILY_CAP_PARAM, "100")
        await set_param(MAIL_INTERNAL_ONLY_PARAM, "1")
        Group, User = get_model("Group"), get_model("User")
        internal = await Group.filter(identifier="core_internal").first()
        portal = await Group.filter(identifier="core_portal").first()
        await User.create(name="Staff", email="staff@acme.test", groups=[["link", [internal.id]]])
        await User.create(name="Client", email="client@example.test", groups=[["link", [portal.id]]])

        await self.Server._send_email_direct(
            author=None, contact_emails=["Staff@Acme.test"], subject="Invitation",
            body="<p>Hello</p>", attachments=[], tracking_identifier=None, layout="Personal")
        for outside in (["customer@example.test"], ["client@example.test"],
                        ["staff@acme.test", "customer@example.test"]):
            with self.assertRaises(UserError) as caught:
                await self.Server._send_email_direct(
                    author=None, contact_emails=outside, subject="Your quote",
                    body="<p>Hello</p>", attachments=[], tracking_identifier=None, layout="Personal")
            self.assertIn("During the trial", str(caught.exception))
        self.assertEqual(len(self.sent), 1)

        await set_param(MAIL_INTERNAL_ONLY_PARAM, "0")
        await self._send()
        self.assertEqual(len(self.sent), 2)

    async def test_a_workspaces_own_server_wins(self):
        await self.Server.create(name="Own", server="smtp.acme.test", port=587, username="me@acme.test")
        config = await self.Server._get_smtp_config()
        self.assertNotEqual(config.get("provider"), "Built-in")

    async def test_mail_to_the_workspace_is_routed_and_replies_thread(self):
        """What the Cloud's inbound service hands a workspace is processed as mail from a
        connected mailbox — through an unsaved incoming-server record standing for the built-in one."""
        from email.message import EmailMessage

        await get_model("IncomingMailServer").filter().delete()
        self.assertEqual(await get_model("IncomingMailServer").inbound_address(), "mail@acme.fullfinity.cloud")
        contact_model = (await get_model("ModelRegistry").filter(name="Contact").get()).id
        await get_model("EmailRoute").filter().update(active=False)
        await get_model("EmailRoute").create(address="support", target_model=contact_model)

        new = EmailMessage()
        new["From"], new["To"], new["Subject"] = "Ann <ann@example.test>", "support@acme.fullfinity.cloud", "Help please"
        new.set_content("My order is late.")
        mailbox = await get_model("IncomingMailServer").new({})
        self.assertTrue(await mailbox._process_inbound_email(new))
        self.assertIsNotNone(await get_model("Contact").filter(name="Help please").first())

        sent = await get_model("Message").queue_email(author=None, contact_emails=["ann@example.test"], subject="Re",
                                                      body="Hi", tracking_identifier="quote-7@acme", layout="Personal")
        reply = EmailMessage()
        reply["From"], reply["To"], reply["Subject"] = "ann@example.test", "mail@acme.fullfinity.cloud", "Re: quote"
        reply["In-Reply-To"] = "<quote-7@acme>"
        reply.set_content("Accepted.")
        self.assertTrue(await mailbox._process_inbound_email(reply))
        answer = await get_model("Message").filter(name="Re: quote", from_email="ann@example.test").first()
        self.assertIsNotNone(answer, "the reply was taken in as a message")
        self.assertEqual((answer.model, answer.document), (sent.model, sent.document))

    async def test_never_outside_cloud(self):
        with mock.patch.object(self.builtin, "saas_mode", lambda: False):
            self.assertFalse(self.builtin.configured())


class TestDeliveryProblems(TestCase):
    """A bounce and a spam complaint land on the email that caused them — one method for the
    provider webhook and the Cloud service's relayed notifications."""

    async def test_bounce_and_complaint_are_marked_on_the_email(self):
        Message = get_model("Message")
        email = await Message.queue_email(author=None, contact_emails=["x@example.test"], subject="Hi",
                                          body="Hi", tracking_identifier="track-1@acme", layout="Personal")
        self.assertTrue(await Message.record_delivery_problem("<track-1@acme>", "550 no such user"))
        self.assertTrue(await Message.record_delivery_problem("track-1@acme", "", complaint=True))
        email = await Message.filter(id=email.id).first()
        self.assertEqual((email.bounced, email.bounce_reason, email.complained), (True, "550 no such user", True))
        self.assertFalse(await Message.record_delivery_problem("unknown@acme", "x"))
