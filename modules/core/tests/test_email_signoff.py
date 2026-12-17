# SPDX-License-Identifier: Apache-2.0
"""
How an email closes — one sign-off, resolved centrally.

A branded email already names the company in its header (or logo) and, with a logo, in the
address line beneath the card. Templates used to sign off with it as well, and a fallback
sign-off printed it again — three copies. So no email template signs itself off, and
`_resolve_signoff` closes an email with the sending person's signature or with nothing.

Also pins that an immediate send is the *same* delivery as a queued one — it used to call
SMTP directly, skipping the sign-off, the tracking pixel and the click-wrapping, and left
the row with no send_state.
"""

import email as email_lib
from unittest.mock import patch

from fullfinity.engine.base import env_ctx, get_model, UserError
from fullfinity.engine.testing import TestCase

SMTP_STUB = {
    "server": "smtp.example.com", "port": 465, "username": "relay@example.com",
    "password": "x", "use_ssl": True, "auth_type": "Password", "record": None,
    "from_email": "relay@example.com", "from_name": "Relay",
}


def html_body(raw: str) -> str:
    """The decoded HTML part — the MIME dump carries it base64-encoded."""
    for part in email_lib.message_from_string(raw).walk():
        if part.get_content_type() == "text/html":
            return part.get_payload(decode=True).decode("utf-8")
    return ""


class _FakeSMTP:
    def __init__(self):
        self.sent = []

    def sendmail(self, envelope_from, recipients, message):
        self.sent.append((envelope_from, recipients, message))

    def quit(self):
        pass


class _ExplodingSMTP(_FakeSMTP):
    def sendmail(self, *args):
        raise OSError("relay refused the connection")


class SignoffTestBase(TestCase):
    async def setUp(self):
        self.user = await self.ensure_admin_user()
        await self.user.fetch_related("contact")
        self.author = self.user.contact
        self.company = await get_model("Company").filter().first()

    async def deliver(self, *, signature=None, fake=None, portal_link=None, **message_vals):
        """Create an email Message, deliver it with SMTP stubbed, return the transmitted body.

        `portal_link` stands in for the portal module's answer to `_resolve_portal_link`, so
        the insertion is testable in core — which owns the insertion but, by design, cannot
        resolve a link itself.
        """
        from fullfinity.modules.core.models import mail as mail_module

        await self.user.update(signature=signature)

        vals = dict(
            content="<p>Body text</p>",
            name="Subject",
            delivery_channel="Email",
            direction="Outbound",
            message_type="Message",
            author=self.author.id,
            company=self.company.id if self.company else None,
            recipients='["customer@example.com"]',
            send_state="Queued",
        )
        vals.update(message_vals)
        msg = (await get_model("Message").create(**vals))[0]

        async def _link(_self):
            return portal_link

        fake = fake or _FakeSMTP()
        with patch.object(type(msg), "_resolve_portal_link", _link):
            with patch.object(mail_module, "_smtp_connect_and_auth", return_value=fake):
                with patch.object(
                    mail_module.OutgoingMailServer, "_get_smtp_config", return_value=SMTP_STUB
                ):
                    await msg.send_now()

        if not fake.sent:
            return msg, None
        return msg, html_body(fake.sent[0][2])


class TestSignoffResolution(SignoffTestBase):
    async def test_signature_is_used_when_the_sender_has_one(self):
        _msg, raw = await self.deliver(signature="<p>Admin — Sales</p>")
        self.assertIn("Admin — Sales", raw)

    async def test_no_signature_means_no_signoff(self):
        """Not the company name: the frame already says who the email is from."""
        msg, _raw = await self.deliver(signature=None)
        self.assertIsNone(msg._resolve_signoff(self.company, self.user))

    async def test_the_company_is_named_once_in_a_branded_email_without_a_logo(self):
        """Header only. It used to be header, sign-off and footer."""
        await self.company.update(image=None)
        _msg, raw = await self.deliver(signature=None, email_layout="Branded")
        self.assertEqual(raw.count(f">{self.company.name}<"), 1, raw)

    async def test_signature_is_the_whole_signoff(self):
        msg, _raw = await self.deliver(signature="<p>Admin — Sales</p>")
        signoff = msg._resolve_signoff(self.company, self.user)
        self.assertEqual(signoff, "<p>Admin — Sales</p>")

    async def test_custom_design_is_never_signed(self):
        """A campaign carries its own footer — nothing is appended, signature or not."""
        await self.user.update(signature="<p>Admin — Sales</p>")
        msg = (await get_model("Message").create(
            content="<p>News</p>", name="News", delivery_channel="Email",
            direction="Outbound", message_type="Message", author=self.author.id,
            recipients='["c@example.com"]', send_state="Queued",
            email_layout="Custom Design",
        ))[0]
        self.assertIsNone(msg._resolve_signoff(self.company, self.user))


PORTAL_LINK = "https://erp.example.com/portal/access/TESTTOKEN"


class TestPortalLinkInsertion(SignoffTestBase):
    """The "View Online" button delivery adds when the portal resolves a link.

    It is added centrally for the same reason the sign-off is: put it in the templates and
    it exists in seven bodies to keep in step, is absent from mail sent ad hoc from a record, and
    disappears the moment a customer edits their template.
    """

    async def test_a_resolved_link_becomes_a_button(self):
        _msg, raw = await self.deliver(portal_link=PORTAL_LINK)
        self.assertIn(PORTAL_LINK, raw)
        self.assertIn("View Online", raw)

    async def test_no_link_means_no_button(self):
        """The ordinary case — an internal note, an unpublished model, no portal installed."""
        _msg, raw = await self.deliver(portal_link=None)
        self.assertNotIn("View Online", raw)

    async def test_a_body_that_already_links_to_the_portal_is_left_alone(self):
        """A payment-link mail carries its own /portal/ URL; a second button under it would
        offer the customer two different destinations for the same document."""
        own = '<p><a href="https://erp.example.com/portal/invoices/7/pay">Pay Now</a></p>'
        _msg, raw = await self.deliver(portal_link=PORTAL_LINK, content=own)
        self.assertNotIn("View Online", raw)
        self.assertIn("/portal/invoices/7/pay", raw)

    async def test_the_button_reads_above_the_signoff(self):
        """Chrome order: the call to action, then who sent it — not a button after the name."""
        _msg, raw = await self.deliver(portal_link=PORTAL_LINK, signature="<p>Admin — Sales</p>")
        self.assertLess(
            raw.index(PORTAL_LINK), raw.index("Admin — Sales"),
            "the action belongs above the sign-off, the way a letter reads",
        )


class TestStripSeededEmailSignoffs(TestCase):
    """`data` id=24: remove the company sign-off the shipped bodies used to stamp.

    Those templates are seeded `apply_once: true`, so deleting the line from the shipped
    `.jinja` never reaches a database that already installed the module — which is why a
    quote emailed from an upgraded install still closed with the company name above the
    sender's signature.
    """

    SEEDED = "sale_order_send_template"
    STALE_LINE = '<p style="margin: 0;" data-anchor="eso_signoff">{{ company.name }}</p>'

    async def _seeded_template(self):
        """The shipped quote template, created here if this graph doesn't install `sales`.

        The hook is core's — one central repair for every module's shipped bodies — but the
        bodies it repairs belong to sales/invoicing/purchase/accounting. Standing the record
        up when it is absent lets the fixture prove the repair on a core-only install and
        exercise the genuine seeded record wherever there is one.
        """
        EmailTemplate = get_model("EmailTemplate")
        template = await EmailTemplate.filter(identifier=self.SEEDED).first()
        if template:
            return template
        return (await EmailTemplate.create(
            identifier=self.SEEDED,
            name="Send Quote/Sales Order",
            subject="Quote from {{ company.name }}",
            content="<p>Placeholder</p>",
            module="sales",
        ))[0]

    async def test_the_stale_signoff_is_removed(self):
        from fullfinity.modules.core.migrations import strip_seeded_email_signoffs

        template = await self._seeded_template()
        body = f"<p>Thanks for your interest.</p>\n{self.STALE_LINE}\n"
        await template.update(content=body)

        await strip_seeded_email_signoffs(env_ctx.get())

        repaired = await self._seeded_template()
        self.assertNotIn("company.name", repaired.content)
        self.assertIn("Thanks for your interest.", repaired.content)

    async def test_it_is_idempotent(self):
        """`-u all` may replay; a second pass must not eat anything else."""
        from fullfinity.modules.core.migrations import strip_seeded_email_signoffs

        template = await self._seeded_template()
        await template.update(content=f"<p>Body</p>\n{self.STALE_LINE}\n")

        await strip_seeded_email_signoffs(env_ctx.get())
        once = (await self._seeded_template()).content
        await strip_seeded_email_signoffs(env_ctx.get())
        twice = (await self._seeded_template()).content

        self.assertEqual(once, twice)

    async def test_a_customer_rewritten_body_is_untouched(self):
        """These templates are apply_once precisely so edits survive. The repair deletes one
        known element — it must never restore or overwrite a body someone has made theirs."""
        from fullfinity.modules.core.migrations import strip_seeded_email_signoffs

        template = await self._seeded_template()
        theirs = "<p>Our own wording, with {{ company.name }} named mid-sentence.</p>"
        await template.update(content=theirs)

        await strip_seeded_email_signoffs(env_ctx.get())

        self.assertEqual((await self._seeded_template()).content, theirs)


class TestTemplatesDoNotSignOff(TestCase):
    """The sign-off is central, so no shipped email body may stamp the company itself."""

    async def test_no_email_template_stamps_the_company_as_a_signoff(self):
        import os
        import re

        repo_root = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
        )
        offenders = []
        for root, _dirs, files in os.walk(os.path.join(repo_root, "fullfinity")):
            for fname in files:
                if not (fname.startswith("email_") and fname.endswith(".jinja")):
                    continue
                if os.path.basename(root) != "templates":
                    continue
                path = os.path.join(root, fname)
                if fname == "email_base_template.jinja":
                    continue  # the wrapper IS the branding
                for lineno, line in enumerate(open(path).read().splitlines(), 1):
                    # A sign-off is the company name standing alone as the line's content.
                    # Naming it inside a sentence ("your statement from Acme") is prose, not
                    # a stamp, and stays.
                    stripped = re.sub(r"<[^>]+>", "", line).strip()
                    if stripped in ("{{ company.name }}", "{{company.name}}"):
                        offenders.append(f"{os.path.relpath(path, repo_root)}:{lineno}")
        self.assertEqual(
            offenders, [],
            "Email templates must not sign off with the company name — the send resolves one "
            "sign-off centrally (signature, else company). Remove the line: " + ", ".join(offenders),
        )


class TestImmediateSendIsTheSameDelivery(SignoffTestBase):
    async def test_immediate_send_applies_the_signoff_and_tracking(self):
        """`send_immediately` used to bypass _deliver_email entirely, losing all of this."""
        from fullfinity.modules.core.models import mail as mail_module

        fake = _FakeSMTP()
        with patch.object(mail_module, "_smtp_connect_and_auth", return_value=fake):
            with patch.object(mail_module.OutgoingMailServer, "_get_smtp_config", return_value=SMTP_STUB):
                await self.user.update(signature="<p>Admin — Sales</p>")
                entry = await get_model("OutgoingMailServer").send_email(
                    author=self.author,
                    contact_emails=["customer@example.com"],
                    subject="Urgent",
                    body="<p>Body</p>",
                    attachments=[],
                    tracking_identifier="track-immediate-1",
                    layout="Personal",
                    send_immediately=True,
                )

        self.assertEqual(entry.send_state, "Sent")
        self.assertIn("Admin — Sales", html_body(fake.sent[0][2]))

    async def test_immediate_send_surfaces_an_smtp_failure_to_the_caller(self):
        """A user is waiting on this one — it must not be recorded quietly as Failed."""
        from fullfinity.modules.core.models import mail as mail_module

        with patch.object(mail_module, "_smtp_connect_and_auth", return_value=_ExplodingSMTP()):
            with patch.object(mail_module.OutgoingMailServer, "_get_smtp_config", return_value=SMTP_STUB):
                with self.assertRaises(UserError):
                    await get_model("OutgoingMailServer").send_email(
                        author=self.author,
                        contact_emails=["customer@example.com"],
                        subject="Urgent",
                        body="<p>Body</p>",
                        attachments=[],
                        tracking_identifier="track-immediate-2",
                        layout="Personal",
                        send_immediately=True,
                    )
