# SPDX-License-Identifier: Apache-2.0
"""Microsoft 365 OAuth mail tests.

Cover the non-network paths: the `auth_type` selection extension, credential encryption
at rest, the id_token mailbox parser, and the token-cache / guard logic. The live HTTP
token exchange/refresh against Azure AD is not exercised here (no live credentials).

Run with:
    ./fullfinity-server -c config.yaml test --module integration_microsoft365
"""

import base64
import json
from datetime import datetime, timezone, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError

from fullfinity.modules.integration_microsoft365.models._microsoft import (
    mailbox_from_id_token,
    refresh_microsoft_access_token,
    MS_SCOPES,
)


def _fake_id_token(claims):
    """Build a JWT-shaped string (header.payload.sig) with the given claims — only the
    middle segment is read by mailbox_from_id_token."""
    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{seg({'alg': 'none'})}.{seg(claims)}.sig"


class TestMicrosoftOAuth(TestCase):
    async def test_auth_type_selection_includes_microsoft(self):
        for model_name in ("OutgoingMailServer", "IncomingMailServer"):
            Model = get_model(model_name)
            choices = Model._fields["auth_type"].choices
            self.assertIn("Password", choices)
            self.assertIn("Microsoft 365", choices)

    async def test_scopes_are_outlook_resource_only(self):
        # SMTP/IMAP tokens must be Outlook-audience; Graph scopes would split the audience.
        self.assertIn("https://outlook.office365.com/SMTP.Send", MS_SCOPES)
        self.assertIn("https://outlook.office365.com/IMAP.AccessAsUser.All", MS_SCOPES)
        self.assertIn("offline_access", MS_SCOPES)
        self.assertNotIn("graph.microsoft.com", MS_SCOPES)

    async def test_mailbox_from_id_token(self):
        tok = _fake_id_token({"preferred_username": "sales@contoso.com", "email": "other@contoso.com"})
        self.assertEqual(mailbox_from_id_token(tok), "sales@contoso.com")
        tok2 = _fake_id_token({"email": "only@contoso.com"})
        self.assertEqual(mailbox_from_id_token(tok2), "only@contoso.com")
        self.assertIsNone(mailbox_from_id_token(None))
        self.assertIsNone(mailbox_from_id_token("not-a-jwt"))

    async def test_client_secret_encrypted_at_rest(self):
        Integration = get_model("Integration")
        integ = await Integration.create(name="MS Enc Test", microsoft_client_secret="azure-secret-xyz")
        raw = await env_ctx.get().conn.fetchval(
            "SELECT microsoft_client_secret FROM integration WHERE id = $1", integ.id
        )
        self.assertTrue(raw.startswith("enc:v1:"))
        self.assertNotIn("azure-secret-xyz", raw)
        fetched = await Integration.filter(id=integ.id).bypass_cache().first()
        self.assertEqual(fetched.microsoft_client_secret, "azure-secret-xyz")

    async def test_tenant_defaults_to_common(self):
        integ = await get_model("Integration").filter(identifier="integration_microsoft365").first()
        # The manifest-seeded integration record defaults the tenant to "common".
        if integ is not None:
            self.assertIn(integ.microsoft_tenant, ("common", None, ""))

    async def test_refresh_returns_cached_token_when_valid(self):
        server = await get_model("OutgoingMailServer").create(
            name="MS Out",
            server="smtp.office365.com",
            port=587,
            use_ssl=False,
            auth_type="Microsoft 365",
            oauth_access_token="cached-ms-token",
            oauth_refresh_token="refresh-ms",
            oauth_token_expiry=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        self.assertEqual(await refresh_microsoft_access_token(server), "cached-ms-token")

    async def test_resolve_none_without_refresh_token(self):
        server = await get_model("IncomingMailServer").create(
            name="MS In",
            server="outlook.office365.com",
            port=993,
            use_ssl=True,
            auth_type="Microsoft 365",
        )
        self.assertIsNone(await server._resolve_access_token())

    async def test_connect_requires_client_creds(self):
        integ = await get_model("Integration").filter(identifier="integration_microsoft365").first()
        if integ:
            await integ.update(microsoft_client_id="", microsoft_client_secret="")
        server = await get_model("OutgoingMailServer").create(
            name="MS Connect Test", server="smtp.office365.com", port=587, use_ssl=False, auth_type="Microsoft 365"
        )
        with self.assertRaises(UserError):
            await server.connect_microsoft365()


class TestConnectAMailbox(TestCase):
    """The provider screen's Connect a Mailbox: one click provisions an outgoing + incoming
    server pair with Microsoft's fixed endpoints and authorizes both with a single consent."""

    async def _integration(self):
        integ = await get_model("Integration").filter(identifier="integration_microsoft365").first()
        if integ is None:
            self.skipTest("the Microsoft 365 integration record is not seeded")
        await integ.update(microsoft_client_id="client-id", microsoft_client_secret="client-secret")
        return integ

    async def test_it_provisions_the_pair_and_starts_one_consent(self):
        import urllib.parse

        integ = await self._integration()
        result = await integ.action_connect_microsoft365_mailbox()

        self.assertEqual(result["type"], "url")
        outgoing = await get_model("OutgoingMailServer").filter(auth_type="Microsoft 365").last()
        incoming = await get_model("IncomingMailServer").filter(auth_type="Microsoft 365").last()
        self.assertEqual((outgoing.server, outgoing.port, outgoing.use_ssl), ("smtp.office365.com", 587, False))
        self.assertEqual((incoming.server, incoming.port, incoming.use_ssl), ("outlook.office365.com", 993, True))
        # Which records the consent writes to is held server-side against the opaque state.
        from fullfinity.modules.integration_microsoft365.models._oauth_state import consume_state

        state = urllib.parse.parse_qs(urllib.parse.urlparse(result["url"]).query)["state"][0]
        saved = await consume_state("mail", state)
        self.assertEqual((saved["model"], saved["record_id"]), ("OutgoingMailServer", outgoing.id))
        self.assertEqual((saved["pair_model"], saved["pair_id"]), ("IncomingMailServer", incoming.id))

    async def test_a_second_click_resumes_the_unauthorized_pair(self):
        integ = await self._integration()
        await integ.action_connect_microsoft365_mailbox()
        await integ.action_connect_microsoft365_mailbox()
        self.assertEqual(
            await get_model("OutgoingMailServer").filter(
                auth_type="Microsoft 365", oauth_refresh_token__isnull=True
            ).count(),
            1,
        )

    async def test_one_consent_authorizes_both_directions(self):
        from fullfinity.modules.integration_microsoft365.models._microsoft import store_mailbox_tokens

        integ = await self._integration()
        await integ.action_connect_microsoft365_mailbox()
        outgoing = await get_model("OutgoingMailServer").filter(auth_type="Microsoft 365").last()
        incoming = await get_model("IncomingMailServer").filter(auth_type="Microsoft 365").last()

        tokens = {
            "access_token": "at",
            "refresh_token": "rt",
            "expires_in": 3600,
            "id_token": _fake_id_token({"preferred_username": "sales@contoso.com"}),
        }
        await store_mailbox_tokens("OutgoingMailServer", outgoing.id, tokens, "IncomingMailServer", incoming.id)

        for Model, rid in ((get_model("OutgoingMailServer"), outgoing.id), (get_model("IncomingMailServer"), incoming.id)):
            server = await Model.filter(id=rid).bypass_cache().first()
            self.assertEqual(server.oauth_refresh_token, "rt")
            self.assertEqual(server.oauth_email, "sales@contoso.com")
            self.assertEqual(server.name, "sales@contoso.com")

    async def test_another_integration_cannot_run_it(self):
        other = (await get_model("Integration").create(name="Not Microsoft"))[0]
        with self.assertRaises(UserError):
            await other.action_connect_microsoft365_mailbox()
