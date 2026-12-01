# SPDX-License-Identifier: Apache-2.0
"""The Microsoft 365 consent flows end to end against a mocked identity platform and Graph.

The OAuth `state` is the only thing standing between a callback and the account it writes
tokens onto, so these pin that a state is single-use, bound to the user who started it, and
opaque (no record ids or user ids in the URL); that the authorization-code exchange sends the
PKCE verifier and stores the tokens where the server-side state says; that a refused token
request reads as a sentence, not Microsoft's error body; and that Graph throttling is retried.

    ./fullfinity-server -c config.yaml test --module integration_microsoft365 -k connect_flow
"""

import base64
import hashlib
import json
import urllib.parse
import uuid
from unittest.mock import patch

import httpx

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError

from fullfinity.modules.integration_microsoft365.models import _microsoft, _graph
from fullfinity.modules.integration_microsoft365.models._oauth_state import (
    issue_state, consume_state, safe_return_url,
)


def _id_token(claims):
    seg = lambda obj: base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{seg({'alg': 'none'})}.{seg(claims)}.sig"


def _mock_http(handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    return patch.object(_microsoft.httpx, "AsyncClient", factory)


class MicrosoftConnectFlowTest(TestCase):
    async def setUp(self):
        await super().setUp()
        integ = await get_model("Integration").filter(identifier="integration_microsoft365").first()
        if integ is None:
            self.skipTest("the Microsoft 365 integration record is not seeded")
        await integ.update(microsoft_client_id="client-id", microsoft_client_secret="client-secret",
                           microsoft_tenant="contoso-tenant")
        self.integ = integ
        self.user = await self._user()
        self.act_as(self.user)

    async def _user(self):
        tag = uuid.uuid4().hex[:6]
        return (await get_model("User").create(name=f"MS {tag}", email=f"ms{tag}@contoso.com"))[0]

    # --- state --------------------------------------------------------------------------

    async def test_state_is_single_use(self):
        state, _ = await issue_state("calendar", return_url="/app")
        self.assertEqual((await consume_state("calendar", state))["return_url"], "/app")
        with self.assertRaises(UserError):
            await consume_state("calendar", state)

    async def test_unknown_state_is_rejected(self):
        with self.assertRaises(UserError):
            await consume_state("calendar", "forged-state-value")
        with self.assertRaises(UserError):
            await consume_state("calendar", None)

    async def test_state_started_by_another_user_is_rejected(self):
        # The account-binding attack: a state minted by one user must not let a different
        # signed-in user complete the consent (and so attach the first user's grant to them,
        # or theirs to the first user).
        state, _ = await issue_state("calendar")
        self.act_as(await self._user())
        with self.assertRaises(UserError):
            await consume_state("calendar", state)

    async def test_state_for_another_purpose_is_rejected(self):
        state, _ = await issue_state("mail", model="OutgoingMailServer", record_id=1)
        with self.assertRaises(UserError):
            await consume_state("calendar", state)

    async def test_return_url_never_leaves_the_site(self):
        self.assertEqual(safe_return_url("https://evil.example/phish"), "/phish")
        self.assertEqual(safe_return_url("//evil.example"), "/")
        self.assertEqual(safe_return_url("https://erp.example.com/app/mail?id=3"), "/app/mail?id=3")
        self.assertEqual(safe_return_url(None), "/")

    async def test_consent_url_carries_no_record_or_user_ids(self):
        result = await self.integ.action_connect_microsoft365_mailbox()
        query = urllib.parse.parse_qs(urllib.parse.urlparse(result["url"]).query)
        state = query["state"][0]
        self.assertNotIn("record_id", state)
        self.assertNotIn("user_id", state)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertIn("login.microsoftonline.com/contoso-tenant/oauth2/v2.0/authorize", result["url"])

    # --- mail ---------------------------------------------------------------------------

    async def test_mail_callback_exchanges_code_and_stores_tokens(self):
        result = await self.integ.action_connect_microsoft365_mailbox()
        query = urllib.parse.parse_qs(urllib.parse.urlparse(result["url"]).query)
        state, challenge = query["state"][0], query["code_challenge"][0]
        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            seen["form"] = dict(urllib.parse.parse_qsl(request.content.decode()))
            return httpx.Response(200, json={
                "access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600,
                "id_token": _id_token({"preferred_username": "sales@contoso.com"}),
            })

        with _mock_http(handler):
            await _microsoft.complete_mail_connect("auth-code", state)

        self.assertEqual(seen["url"], "https://login.microsoftonline.com/contoso-tenant/oauth2/v2.0/token")
        self.assertEqual(seen["form"]["code"], "auth-code")
        verifier = seen["form"]["code_verifier"]
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(expected, challenge)
        for model in ("OutgoingMailServer", "IncomingMailServer"):
            server = await get_model(model).filter(auth_type="Microsoft 365").order_by("id DESC").bypass_cache().first()
            self.assertEqual(server.oauth_refresh_token, "rt-1")
            self.assertEqual(server.oauth_email, "sales@contoso.com")

    async def test_refused_exchange_is_a_readable_error(self):
        result = await self.integ.action_connect_microsoft365_mailbox()
        state = urllib.parse.parse_qs(urllib.parse.urlparse(result["url"]).query)["state"][0]

        def handler(request):
            return httpx.Response(400, json={
                "error": "invalid_client",
                "error_description": "AADSTS7000215: Invalid client secret provided. Trace ID: 1234",
            })

        with _mock_http(handler), self.assertRaises(UserError) as caught:
            await _microsoft.complete_mail_connect("auth-code", state)
        self.assertNotIn("AADSTS", str(caught.exception))
        self.assertIn("Client Secret", str(caught.exception))

    async def test_unreachable_token_endpoint_is_a_readable_error(self):
        result = await self.integ.action_connect_microsoft365_mailbox()
        state = urllib.parse.parse_qs(urllib.parse.urlparse(result["url"]).query)["state"][0]

        def handler(request):
            raise httpx.ConnectTimeout("timed out", request=request)

        with _mock_http(handler), self.assertRaises(UserError):
            await _microsoft.complete_mail_connect("auth-code", state)

    # --- calendar -----------------------------------------------------------------------

    async def test_calendar_callback_stores_tokens_on_the_user_who_started_it(self):
        url = await _graph.start_calendar_connect(self.integ, "https://erp.example.com/app/profile")
        state = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]

        def handler(request):
            return httpx.Response(200, json={"access_token": "g-at", "refresh_token": "g-rt", "expires_in": 3600})

        with _mock_http(handler):
            return_url = await _graph.complete_calendar_connect("code", state)
        self.assertEqual(return_url, "/app/profile")
        user = await get_model("User").filter(id=self.user.id).bypass_cache().first()
        self.assertEqual(user.microsoft_refresh_token, "g-rt")

    async def test_graph_throttling_is_retried(self):
        calls = []

        def handler(request):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"error": {"code": "TooManyRequests"}})
            return httpx.Response(200, json={"value": []})

        with _mock_http(handler):
            status, data = await _graph._graph("GET", "/me/events", "token")
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 2)

    async def test_graph_error_never_shows_the_raw_body(self):
        message = _graph.graph_error_message(400, {"error": {"code": "ErrorInvalidRequest", "message": "Bad attendee."}})
        self.assertEqual(message, "Bad attendee.")
        self.assertIn("Reconnect", _graph.graph_error_message(401, {"error": {"code": "InvalidAuthenticationToken"}}))
