# SPDX-License-Identifier: Apache-2.0
"""A branded email is laid out in the language it is written in.

The body of a customer email is already rendered in the RECIPIENT's language (the contact's,
via `language_settings_for`), and the delivery-time chrome — the portal button, the sign-off —
is translated the same way by `_recipient_text`. The company-branding wrapper was the one
piece still resolving `t()` against the *current user*, which on the send cron is the
scheduler, and it opened with a hardcoded `<html lang="en">` and no `dir` at all.

So an Arabic customer received Arabic text framed in an English footer inside a left-to-right
document. These pin the three pieces of the fix: the wrapper declares the language, it
declares the direction, and both come from the addressed contact rather than the sender.

`dir` is emitted unconditionally, so every direction assertion is paired with its LTR
counterpart — otherwise a regression that hardcoded `rtl` would pass just as happily.
"""

from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# Absolute, not relative: the runner loads each test file standalone, so a `from .x import`
# dies at import time with "no known parent package" — and a load error is reported without
# failing the run, so the whole file silently never executes.
from fullfinity.modules.core.tests.test_email_signoff import SMTP_STUB, _FakeSMTP, html_body


class EmailDirectionBase(TestCase):
    async def setUp(self):
        self.user = await self.ensure_admin_user()
        await self.user.fetch_related("contact")
        self.author = self.user.contact
        self.company = await get_model("Company").filter().first()

    async def _arabic(self):
        # Seeded languages ship disabled until an admin enables one; a contact can carry a
        # language nobody has switched on for the UI, so the lookup reaches past that filter.
        language = await get_model("Language").filter(code__eq="ar").include_archived().first()
        self.assertIsNotNone(language, "core seeds an Arabic language record")
        self.assertEqual(language.direction, "rtl")
        return language

    async def _deliver_to(self, recipient_contact):
        """Deliver a branded email addressed to `recipient_contact`; return the HTML sent."""
        from fullfinity.modules.core.models import mail as mail_module

        message = (await get_model("Message").create(
            content="<p>Body text</p>",
            name="Subject",
            delivery_channel="Email",
            direction="Outbound",
            message_type="Message",
            author=self.author.id,
            company=self.company.id if self.company else None,
            recipients='["customer@example.com"]',
            contacts=[["link", [recipient_contact.id]]],
            send_state="Queued",
        ))[0]

        async def _no_link(_self):
            return None

        fake = _FakeSMTP()
        with patch.object(type(message), "_resolve_portal_link", _no_link):
            with patch.object(mail_module, "_smtp_connect_and_auth", return_value=fake):
                with patch.object(
                    mail_module.OutgoingMailServer, "_get_smtp_config", return_value=SMTP_STUB
                ):
                    await message.send_now()

        self.assertTrue(fake.sent, "the email was never transmitted")
        return html_body(fake.sent[0][2])

    async def _recipient(self, email, language=None):
        contact = (await get_model("Contact").create(
            name="Direction Test Customer", email=email,
        ))[0]
        if language:
            await contact.update(language=language.id)
        return contact


class TestBrandedEmailDeclaresItsLanguage(EmailDirectionBase):
    async def test_english_recipient_gets_an_ltr_document(self):
        html = await self._deliver_to(await self._recipient("ltr@example.com"))
        self.assertIn('dir="ltr"', html)

    async def test_arabic_recipient_gets_an_rtl_document(self):
        arabic = await self._arabic()
        html = await self._deliver_to(await self._recipient("rtl@example.com", arabic))
        self.assertIn('lang="ar"', html)
        self.assertIn('dir="rtl"', html)

    async def test_direction_survives_a_stripped_html_wrapper(self):
        """Several major mail clients render only the body's inner markup and drop the
        <html>/<head> wrapper, so a direction declared once at the top would never reach the
        reader. It is repeated on <body> and on the outer wrapper table."""
        arabic = await self._arabic()
        html = await self._deliver_to(await self._recipient("rtl2@example.com", arabic))

        after_body = html.split("<body", 1)[1]
        self.assertGreaterEqual(
            after_body.count('dir="rtl"'), 2,
            "direction must be declared on <body> AND the wrapper table, not only on <html>",
        )

    async def test_language_follows_the_recipient_not_the_sender(self):
        """The whole point. The sending user stays English throughout; only the addressed
        contact is Arabic, and the document must follow the contact."""
        arabic = await self._arabic()
        await self.user.fetch_related("language")
        self.assertNotEqual(
            (self.user.language.code if self.user.language else "en"), "ar",
            "this test is only meaningful while the sender is not Arabic",
        )

        html = await self._deliver_to(await self._recipient("follow@example.com", arabic))
        self.assertIn('dir="rtl"', html)
