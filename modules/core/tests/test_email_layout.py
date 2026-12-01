# SPDX-License-Identifier: Apache-2.0
"""How an email is dressed follows WHO is speaking — `Message.email_layout`.

Every email used to go out in the company's branded frame unless its caller remembered to turn
that off, so a salesperson's one-line reply typed on a record arrived as a card with a banner
and an address footer: a form letter, sorted into Gmail's Promotions tab, quoted back card
inside card on every reply. Three layouts now, and the producer must name one:

- Personal: a person writing — plain, their signature, no frame.
- Branded: a document or system email — the company's frame.
- Custom Design: a finished design (a campaign) — sent exactly as written.

Also the fixture for ledger entry 47, which carries the old Boolean onto the layout.
"""

import email as email_lib
from unittest.mock import patch

from fullfinity.engine.base import Model, get_model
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


class EmailLayoutTestBase(TestCase):
    """Test files are loaded by path, not as a package, so this harness is a deliberate copy
    of the one in test_email_signoff.py rather than an import."""

    async def setUp(self):
        self.user = await self.ensure_admin_user()
        await self.user.fetch_related("contact")
        self.author = self.user.contact
        self.company = await get_model("Company").filter().first()
        await self.company.update(image=None, street="1 Harbour Road", city="Sometown")

    async def deliver(self, layout, *, signature="<p>Sam — Sales</p>", body="<p>Thursday works.</p>"):
        from fullfinity.modules.core.models import mail as mail_module

        await self.user.update(signature=signature)
        msg = (await get_model("Message").create(
            content=body,
            name="Re: your order",
            delivery_channel="Email",
            direction="Outbound",
            message_type="Message",
            author=self.author.id,
            company=self.company.id,
            recipients='["customer@example.com"]',
            send_state="Queued",
            email_layout=layout,
        ))[0]

        async def _no_link(_self):
            return None

        fake = _FakeSMTP()
        with patch.object(type(msg), "_resolve_portal_link", _no_link):
            with patch.object(mail_module, "_smtp_connect_and_auth", return_value=fake):
                with patch.object(
                    mail_module.OutgoingMailServer, "_get_smtp_config", return_value=SMTP_STUB
                ):
                    await msg.send_now()

        self.assertTrue(fake.sent, "the email was never transmitted")
        for part in email_lib.message_from_string(fake.sent[0][2]).walk():
            if part.get_content_type() == "text/html":
                return part.get_payload(decode=True).decode("utf-8")
        self.fail("the transmitted email carried no HTML part")


class TestPersonalLayout(EmailLayoutTestBase):
    async def test_a_personal_email_has_no_frame(self):
        html = await self.deliver("Personal")
        self.assertIn("Thursday works.", html)
        self.assertNotIn("email-container", html, "no card")
        self.assertNotIn("1 Harbour Road", html, "no address footer")
        self.assertNotIn("Powered by", html)
        self.assertNotIn(f">{self.company.name}<", html, "no banner naming the company")

    async def test_it_is_signed_by_the_person(self):
        html = await self.deliver("Personal")
        self.assertIn("Sam — Sales", html)
        self.assertLess(html.index("Thursday works."), html.index("Sam — Sales"))

    async def test_it_declares_its_language_and_direction(self):
        html = await self.deliver("Personal")
        self.assertIn('lang="', html)
        self.assertIn('dir="ltr"', html)

    async def test_no_signature_means_nothing_is_appended(self):
        """Not the company name — that would be the frame creeping back in."""
        html = await self.deliver("Personal", signature=None)
        self.assertNotIn(self.company.name, html)


class TestBrandedLayout(EmailLayoutTestBase):
    async def test_a_branded_email_is_framed(self):
        html = await self.deliver("Branded")
        self.assertIn("email-container", html)
        self.assertIn("Thursday works.", html)
        self.assertIn("1 Harbour Road", html)

    async def test_the_company_is_named_once(self):
        """Header (no logo here) — not again as a sign-off, not again in the footer."""
        html = await self.deliver("Branded", signature=None)
        self.assertEqual(html.count(f">{self.company.name}<"), 1, html)

    async def test_the_footer_names_the_company_when_the_header_shows_a_logo(self):
        """With a logo the name isn't written anywhere else, so the address line says it."""
        from fullfinity.modules.core.models import mail as mail_module

        async def _logo_url(*_args):
            return "https://cdn.example.com/logo.png"

        async def _no_inline(*_args):
            return None

        with patch.object(type(self.company), "image", 1), \
                patch.object(mail_module.OutgoingMailServer, "_load_inline_logo", _no_inline), \
                patch.object(mail_module.OutgoingMailServer, "_remote_logo_url", _logo_url):
            html = await self.deliver("Branded", signature=None)
        self.assertIn('src="https://cdn.example.com/logo.png"', html)
        self.assertEqual(html.count(f">{self.company.name}<"), 1, html)


class TestCustomDesignLayout(EmailLayoutTestBase):
    async def test_a_custom_design_is_sent_as_written(self):
        own = "<table><tr><td>Our autumn collection</td></tr></table>"
        html = await self.deliver("Custom Design", body=own)
        self.assertIn(own, html)
        self.assertNotIn("email-container", html)
        self.assertNotIn("email-personal", html)
        self.assertNotIn("Sam — Sales", html, "a campaign carries its own footer")


class TestWhoDecides(EmailLayoutTestBase):
    async def test_a_message_posted_to_a_record_goes_out_personal(self):
        """The chat-panel reply — the case that started this."""
        Contact = get_model("Contact")
        customer = await Contact.create(name="Layout Customer", email="layout.customer@example.com")
        seen = []

        async def _capture(*_args, **kwargs):
            seen.append(kwargs.get("layout"))

        with patch.object(get_model("OutgoingMailServer"), "send_email", _capture):
            await get_model("Message").create_message(
                body="<p>Thursday works.</p>", subject="Re: order", author=self.author,
                message_type="Message", model="Contact", document=customer.id,
                contacts=[[customer.id]], attachments=[], send=True,
            )
        self.assertEqual(seen, ["Personal"])

    async def test_the_composer_route_brands_a_template_send_only(self):
        from fullfinity.modules.core.routes.message import MessageController

        Contact = get_model("Contact")
        customer = await Contact.create(name="Route Customer", email="route.customer@example.com")
        seen = []

        async def _capture(*_args, **kwargs):
            seen.append(kwargs.get("layout"))

        with patch.object(get_model("Message"), "create_message", _capture):
            for template in (None, 12):
                body = {"body": "<p>Hi</p>", "model": "Contact", "document": customer.id,
                        "message_type": "Message", "contacts": [["link", customer.id]]}
                if template:
                    body["template"] = template
                await MessageController().send_message(None, body)
        self.assertEqual(seen, ["Personal", "Branded"])


class TestLedgerEntry47(TestCase):
    async def test_unbranded_rows_become_custom_design(self):
        """The old Boolean, re-created for the fixture, is carried onto the layout."""
        from fullfinity.modules.core.migrations import message_branding_flag_to_email_layout

        env = type(self).env
        conn = env.conn
        Message = get_model("Message")
        campaign_row = (await Message.create(content="<p>x</p>", name="Campaign",
                                             delivery_channel="Email"))[0]
        plain_row = (await Message.create(content="<p>y</p>", name="Invoice",
                                          delivery_channel="Email"))[0]
        await Model.flush("Message")
        await self.execute_ddl("ALTER TABLE message ADD COLUMN use_company_branding boolean DEFAULT true")
        await conn.execute("UPDATE message SET use_company_branding = false WHERE id = $1", campaign_row.id)

        await message_branding_flag_to_email_layout(env)

        async def layout(row):
            return await conn.fetchval("SELECT email_layout FROM message WHERE id = $1", row.id)

        self.assertEqual(await layout(campaign_row), "Custom Design")
        self.assertEqual(await layout(plain_row), "Branded")
        await self.execute_ddl("ALTER TABLE message DROP COLUMN use_company_branding")

    async def test_a_database_without_the_old_column_is_left_alone(self):
        from fullfinity.modules.core.migrations import message_branding_flag_to_email_layout

        await message_branding_flag_to_email_layout(type(self).env)
