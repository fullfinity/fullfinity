# SPDX-License-Identifier: Apache-2.0
"""A branded email paints in the company's OWN brand colour.

The wrapper used to hardcode a slate `#2c3e50` in its header and never read
`Configuration.brand_color` at all, so setting a brand colour changed the PDF reports and
left every email looking the same. Worse, the three surfaces that *did* read the setting
each invented their own stand-in for "not configured" (slate here, `#0d6efd` in reports),
so an untouched company saw the settings form say `#1a1a1a` and got neither.

Pins: the accent rule and the "View Online" button both paint in the resolved colour, an
unstored setting resolves to the declared default rather than a stand-in, and the header's
text never sits on the brand colour, so a pale one cannot make it unreadable.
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


class TestBrandColorReachesTheEmail(TestCase):
    """Delivers a real branded email with SMTP stubbed and reads the transmitted HTML.

    Test files are loaded by path, not as a package, so this harness is a deliberate copy
    of the one in test_email_signoff.py rather than an import.
    """

    async def setUp(self):
        self.user = await self.ensure_admin_user()
        await self.user.fetch_related("contact")
        self.author = self.user.contact
        self.company = await get_model("Company").filter().first()

    async def deliver(self, *, portal_link=None):
        from fullfinity.modules.core.models import mail as mail_module

        msg = (await get_model("Message").create(
            content="<p>Body text</p>",
            name="Subject",
            delivery_channel="Email",
            direction="Outbound",
            message_type="Message",
            author=self.author.id,
            company=self.company.id if self.company else None,
            recipients='["customer@example.com"]',
            send_state="Queued",
        ))[0]

        async def _link(_self):
            return portal_link

        fake = _FakeSMTP()
        with patch.object(type(msg), "_resolve_portal_link", _link):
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

    async def _set_brand(self, color):
        await get_model("CompanyConfig").set_value("brand_color", color, self.company.id)

    async def test_accent_paints_in_the_configured_brand_color(self):
        await self._set_brand("#7b2d8e")
        raw = await self.deliver()
        self.assertIn("background-color: #7b2d8e", raw)
        self.assertNotIn("#2c3e50", raw)

    async def test_portal_button_paints_in_the_same_color(self):
        await self._set_brand("#7b2d8e")
        raw = await self.deliver(portal_link="https://example.com/portal/x/1")
        self.assertIn('bgcolor="#7b2d8e"', raw)

    async def test_unset_resolves_to_the_declared_default_not_a_standin(self):
        """`get_config` hands back the value the settings form is showing the user."""
        declared = get_model("Configuration")._fields["brand_color"].default
        raw = await self.deliver()
        self.assertIn(f"background-color: {declared}", raw)

    async def test_the_brand_color_never_sits_behind_text(self):
        """The brand is an accent rule, not a banner the name is printed on — a pale brand
        colour used to make white header text unreadable, and a dark one made the header the
        loudest thing in the email."""
        await self._set_brand("#ffe066")
        # No logo on the company → the header renders the name as text.
        with patch.object(type(self.company), "image", None):
            raw = await self.deliver()
        self.assertIn("background-color: #ffe066", raw)
        self.assertIn("color: #18181b; font-size: 18px", raw)


class TestBrandColorHasOneResolution(TestCase):
    async def test_no_surface_carries_its_own_fallback_color(self):
        """The stand-in constants are what made the surfaces disagree — keep them gone."""
        import os
        import re

        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
        targets = [
            "fullfinity/modules/core/models/mail.py",
            "fullfinity/modules/core/models/email_message.py",
            "fullfinity/engine/reports.py",
        ]
        offenders = []
        for rel in targets:
            for lineno, line in enumerate(open(os.path.join(repo_root, rel)).read().splitlines(), 1):
                if "brand_color" not in line and "brand" not in line.lower():
                    continue
                if re.search(r'or\s+"#[0-9a-fA-F]{3,6}"', line):
                    offenders.append(f"{rel}:{lineno}")
        self.assertEqual(
            offenders,
            [],
            "Resolve the brand colour through Configuration.get_config (which returns the "
            "declared default when unstored) — a per-file fallback colour is what made the "
            "email header, the portal button and the PDF reports disagree: " + ", ".join(offenders),
        )

    def test_ink_contrasts_with_the_brand_color(self):
        from fullfinity.modules.core.models._branding import on_brand_text

        self.assertEqual(on_brand_text("#1a1a1a"), "#ffffff")
        self.assertEqual(on_brand_text("#7b2d8e"), "#ffffff")
        self.assertEqual(on_brand_text("#ffe066"), "#1a1a1a")
        self.assertEqual(on_brand_text("#fff"), "#1a1a1a")
        # Unparseable input must not blow up a send.
        self.assertEqual(on_brand_text(""), "#ffffff")
        self.assertEqual(on_brand_text("rebeccapurple"), "#ffffff")
