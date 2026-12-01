# SPDX-License-Identifier: Apache-2.0
"""Gmail OAuth mail tests.

Cover the non-network paths of the OAuth mail seam: the XOAUTH2 SASL string, the
`auth_type` selection extension, credential encryption at rest, and the token-cache /
guard logic in `refresh_google_access_token` and the connect flow. The actual HTTP token
exchange/refresh against Google is not exercised here (no live credentials).

Run with:
    ./fullfinity-server -c config.yaml test --module integration_google
"""

from datetime import datetime, timezone, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError

from fullfinity.modules.core.models.mail import _xoauth2_string
from fullfinity.modules.integration_google.models._google import refresh_google_access_token


class TestGmailOAuth(TestCase):
    async def test_xoauth2_string_format(self):
        s = _xoauth2_string("user@example.com", "TOK123")
        self.assertEqual(s, "user=user@example.com\x01auth=Bearer TOK123\x01\x01")

    async def test_auth_type_selection_includes_gmail(self):
        # The provider's _selection_add composes "Gmail" onto both mail-server models.
        for model_name in ("OutgoingMailServer", "IncomingMailServer"):
            Model = get_model(model_name)
            choices = Model._fields["auth_type"].choices
            self.assertIn("Password", choices)
            self.assertIn("Gmail", choices)

    async def test_client_secret_encrypted_at_rest(self):
        Integration = get_model("Integration")
        integ = await Integration.create(name="Gmail Enc Test", google_client_secret="super-secret-value")
        raw = await env_ctx.get().conn.fetchval(
            "SELECT google_client_secret FROM integration WHERE id = $1", integ.id
        )
        self.assertTrue(raw.startswith("enc:v1:"))
        self.assertNotIn("super-secret-value", raw)
        fetched = await Integration.filter(id=integ.id).bypass_cache().first()
        self.assertEqual(fetched.google_client_secret, "super-secret-value")

    async def test_refresh_returns_cached_token_when_valid(self):
        # A token that is not near expiry is returned as-is, with no network call.
        server = await get_model("OutgoingMailServer").create(
            name="Gmail Out",
            server="smtp.gmail.com",
            port=465,
            use_ssl=True,
            auth_type="Gmail",
            oauth_access_token="cached-token",
            oauth_refresh_token="refresh-abc",
            oauth_token_expiry=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        token = await refresh_google_access_token(server)
        self.assertEqual(token, "cached-token")

    async def test_resolve_access_token_none_without_refresh_token(self):
        # Expired/absent access token and no refresh token → None (mailbox not connected).
        server = await get_model("IncomingMailServer").create(
            name="Gmail In",
            server="imap.gmail.com",
            port=993,
            use_ssl=True,
            auth_type="Gmail",
        )
        self.assertIsNone(await server._resolve_access_token())

    async def test_resolve_access_token_none_for_password_auth(self):
        # Password servers never carry a token.
        server = await get_model("OutgoingMailServer").create(
            name="Basic Out", server="smtp.example.com", port=587, use_ssl=False, auth_type="Password"
        )
        self.assertIsNone(await server._resolve_access_token())

    async def test_connect_requires_client_creds(self):
        # With the Gmail integration present but no client credentials configured, starting
        # the connect flow raises rather than sending the user to a broken consent screen.
        integ = await get_model("Integration").filter(identifier="integration_google").first()
        if integ:
            await integ.update(google_client_id="", google_client_secret="")
        server = await get_model("OutgoingMailServer").create(
            name="Connect Test", server="smtp.gmail.com", port=465, use_ssl=True, auth_type="Gmail"
        )
        with self.assertRaises(UserError):
            await server.connect_gmail()
