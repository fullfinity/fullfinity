# SPDX-License-Identifier: Apache-2.0
"""The company logo in a branded email travels with the message, not as a link.

`Company.image` is a `File` field, so the column holds an Attachment id — not a path and not
a URL. The branded-email header used to interpolate that integer straight into
`/filestore/<id>`, which is wrong three times over: the route is `/filestore/<action>/<id>`,
the address is relative (a mail client has no origin to resolve it against), and a company
logo is not a `public=True` attachment, so the route refuses it without a signature. The
failure was invisible from inside the app — the branding block swallows exceptions and this
one didn't even raise, it just produced an <img> resolving to nothing in the recipient's inbox.

A correct link would still be the wrong mechanism: Gmail and Outlook block remote images by
default, so the logo would stay a placeholder until the reader clicks "display images". So
the logo is carried as an inline `cid:` part, and links only when it is too large to ship to
every recipient of every send.

The MIME shape is the fragile part and is asserted directly: a cid: reference resolves only
within the `multipart/related` subtree holding the body, while real attachments have to stay
on the outer `mixed` part or they turn into artwork the body never draws.
"""

import email as email_lib
from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

_MISSING = object()

# A 1x1 PNG, uploaded the way the form does it, so the File field really creates the
# Attachment and writes the bytes rather than a stub standing in for storage.
PNG_1X1 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="

BASE_URL = "https://mail.example.com"


class _FakeSMTP:
    """Stands in for the connected smtplib server, capturing what would be transmitted."""

    def __init__(self):
        self.sent = []

    def sendmail(self, envelope_from, recipients, message):
        self.sent.append((envelope_from, recipients, message))

    def quit(self):
        pass


class TestBrandedEmailLogo(TestCase):
    async def setUp(self):
        await get_model("OutgoingMailServer").filter().delete()

        self.user = await self.ensure_admin_user()
        await self.user.fetch_related("contact", "default_company")
        if not self.user.default_company:
            company = await get_model("Company").filter().first()
            await self.user.update(default_company=company.id)
            await self.user.fetch_related("default_company")
        self.company = self.user.default_company
        self.act_as(self.user)

        for key, value in (
            ("SMTP_SERVER", "smtp.example.com"),
            ("SMTP_PORT", 465),
            ("SMTP_USERNAME", "notifications@fullfinity.com"),
            ("SMTP_PASSWORD", "secret"),
            ("SMTP_FROM_EMAIL", "notifications@fullfinity.com"),
            ("SMTP_FROM_NAME", "Fullfinity"),
            ("BASE_URL", BASE_URL),
        ):
            self.set_config(key, value)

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

    async def _set_logo(self) -> int:
        """Give the company a logo the way the form does; return its attachment id."""
        await self.company.update(image=f"logo.png;image/png;base64,{PNG_1X1}")
        return (await get_model("Company").filter(id=self.company.id).first()).image

    async def _send_branded(self, attachments=None):
        """Drive a real branded send with SMTP stubbed; return the parsed message."""
        from fullfinity.modules.core.models import mail as mail_module

        fake = _FakeSMTP()
        with patch.object(mail_module, "_smtp_connect_and_auth", return_value=fake):
            await get_model("OutgoingMailServer")._send_email_direct(
                author=self.user.contact,
                contact_emails=["customer@example.com"],
                subject="Hello",
                body="<p>Hi</p>",
                attachments=attachments or [],
                tracking_identifier=None,
                layout="Branded",
                company=self.company,
            )

        _envelope_from, _recipients, raw = fake.sent[0]
        return email_lib.message_from_string(raw)

    def _html(self, message) -> str:
        for part in message.walk():
            if part.get_content_type() == "text/html":
                # decode=True so the assertions hold whichever transfer encoding was chosen.
                return part.get_payload(decode=True).decode("utf-8")
        self.fail("branded email carried no text/html part")

    def _logo_part(self, message):
        for part in message.walk():
            if part.get("Content-ID") == "<companylogo>":
                return part
        return None

    async def test_logo_travels_inline_as_a_cid_part(self):
        await self._set_logo()

        message = await self._send_branded()

        self.assertIn('src="cid:companylogo"', self._html(message))
        logo = self._logo_part(message)
        self.assertIsNotNone(logo, "no part carries the logo's Content-ID")
        self.assertEqual(logo.get_content_type(), "image/png")
        # Inline, or the client lists it as a downloadable file instead of drawing it.
        self.assertTrue(logo.get("Content-Disposition", "").startswith("inline"))
        # The bytes really travelled — this is the point of embedding rather than linking.
        self.assertGreater(len(logo.get_payload(decode=True)), 0)
        # Nothing remote to fetch, so nothing for a client to block.
        self.assertNotIn("/filestore/", self._html(message))

    async def test_the_logo_part_sits_in_the_related_subtree_with_the_body(self):
        """A cid: reference resolves only within the multipart/related part holding the body.

        Attached beside it on the outer `mixed` part the message still parses, still passes a
        naive "is the image there" check, and still shows no logo in a real client.
        """
        await self._set_logo()

        message = await self._send_branded()

        related = [p for p in message.walk() if p.get_content_type() == "multipart/related"]
        self.assertEqual(len(related), 1, "the body and its logo need exactly one related subtree")
        subtypes = [p.get_content_type() for p in related[0].get_payload()]
        self.assertIn("text/html", subtypes)
        self.assertIn("image/png", subtypes)

    async def test_real_attachments_stay_outside_the_related_subtree(self):
        """A document the recipient keeps is not artwork the body draws."""
        await self._set_logo()
        attachment_id = await get_model("Attachment").create_from_file(
            file_content=PNG_1X1, filename="invoice.pdf"
        )
        attachment = await get_model("Attachment").filter(id=attachment_id).first()

        message = await self._send_branded(attachments=[attachment])

        related = [p for p in message.walk() if p.get_content_type() == "multipart/related"][0]
        related_types = [p.get_content_type() for p in related.get_payload()]
        self.assertEqual(sorted(related_types), ["image/png", "text/html"])

        dispositions = [p.get("Content-Disposition", "") for p in message.walk()]
        self.assertTrue(
            any(d.startswith("attachment") and "invoice.pdf" in d for d in dispositions),
            f"the attachment did not survive the related subtree: {dispositions}",
        )

    async def test_oversized_logo_links_instead_of_embedding(self):
        """An inline part is paid on every recipient of every send, so a big logo links."""
        from fullfinity.modules.core.models.mail import _MAX_INLINE_LOGO_BYTES

        logo_id = await self._set_logo()
        logo = await get_model("Attachment").filter(id=logo_id).first()
        await logo.update(file_size=_MAX_INLINE_LOGO_BYTES + 1)

        message = await self._send_branded()
        html = self._html(message)

        self.assertIsNone(self._logo_part(message), "an oversized logo must not travel inline")
        # The route's own shape (`/filestore/<action>/<id>`), absolute, and signed — a logo
        # is not a public attachment, so an unsigned URL would be refused.
        self.assertIn(f"{BASE_URL}/filestore/view/{logo_id}?", html)
        self.assertIn("sig=", html)
        # The exact broken form this replaced — pinned so it cannot come back.
        self.assertNotIn(f'src="/filestore/{logo_id}"', html)

    async def test_company_without_a_logo_prints_its_name(self):
        """No logo is a normal state, not a broken image."""
        await self.company.update(image="")

        message = await self._send_branded()
        html = self._html(message)

        self.assertIsNone(self._logo_part(message))
        self.assertNotIn("/filestore/", html)
        self.assertNotIn("cid:", html)
        self.assertIn(self.company.name, html)
