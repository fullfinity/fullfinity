# SPDX-License-Identifier: Apache-2.0
"""A self-registered account starts in the language its browser asked for.

The website and portal follow the browser while a user has no language of their own, so a
blank language looked fine on screen. An email, a PDF or a scheduled notice has no browser to
ask: it reads the stored language — the login's, or the contact's — and every message to a
customer who signed up in Arabic went out in English.

Run: ./fullfinity-server -c config.yaml test --module core -k test_signup_language
"""

from types import SimpleNamespace
from unittest.mock import patch

from fullfinity.engine.api import auth
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class SignupLanguageTest(TestCase):
    async def setUp(self):
        Params = get_model("Params")
        existing = await Params.filter(name="allow_signup").first()
        if existing:
            await existing.update(value="True")
        else:
            await Params.create(name="allow_signup", value="True")
        Language = get_model("Language")
        self.arabic = await Language.filter(code="ar").include_archived().first()
        await self.arabic.update(active=True)
        french = await Language.filter(code="fr").include_archived().first()
        await french.update(active=False)

    async def _sign_up(self, email, accept_language):
        request = SimpleNamespace(headers={"accept-language": accept_language} if accept_language else {},
                                  cookies={}, client=None)
        User = get_model("User")
        sent = {}
        original = User._send_signup_confirmation

        async def capture(**kwargs):
            sent["token"] = kwargs["token"]
            return await original(**kwargs)

        # The account exists once its emailed link is followed (`confirm_signup`).
        with patch.object(auth, "_require_altcha", lambda payload: None), \
                patch.object(User, "_send_signup_confirmation", capture):
            await auth.create_user(auth.UserAuth(email=email, password="s3cret-pass"), request=request)
        await auth.confirm_signup(auth.SignupConfirm(token=sent["token"]), request=request)
        user = await get_model("User").filter(email=email).prefetch_related("language", "contact").first()
        await user.contact.fetch_related("language")
        return user

    async def test_the_browser_language_is_stored_on_the_login_and_the_contact(self):
        user = await self._sign_up("arabic-reader@example.com", "ar-AE,ar;q=0.9,en;q=0.5")
        self.assertEqual(user.language.id, self.arabic.id)
        self.assertEqual(user.contact.language.id, self.arabic.id)

    async def test_a_language_the_installation_does_not_offer_is_skipped(self):
        # French is asked for first but not active; English is next and is.
        user = await self._sign_up("french-reader@example.com", "fr-FR,fr;q=0.9,en;q=0.8")
        self.assertEqual(user.language.code, "en")

    async def test_no_header_leaves_the_installation_default(self):
        user = await self._sign_up("no-header@example.com", None)
        self.assertIsNone(user.language)
        self.assertIsNone(user.contact.language)
