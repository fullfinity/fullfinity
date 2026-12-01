# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The authorization flow, and the refusals that make it worth having.

An OAuth server is mostly its failure cases. Every test below that asserts a refusal is
guarding something that, done wrong, hands an attacker a working credential:

  * a redirect matched by prefix rather than exactly → codes delivered to an attacker's host
  * a code that can be spent twice → a stolen code is as good as the real one
  * PKCE not verified → an intercepted code is redeemable without the verifier
  * a token without an audience → a token minted here works somewhere else
  * a refresh token that does not rotate → a stolen one lives until it expires, silently

Run with:
    ./fullfinity-server -c config.yaml test --module mcp -k oauth
"""
import base64
import hashlib
from datetime import datetime, timedelta

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.mcp.models.oauth import (
    ACCESS_PREFIX,
    REFRESH_PREFIX,
    hash_secret,
)
from fullfinity.enterprise.mcp.routes.oauth import _s256

VERIFIER = "a" * 64
CHALLENGE = _s256(VERIFIER)
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


async def _client(is_public=True, redirects=REDIRECT):
    McpClient = get_model("McpClient")
    return await McpClient.issue(
        name="Test Assistant", redirect_uris=redirects, is_public=is_public,
    )


class TestPkce(TestCase):
    async def test_the_transformation_matches_the_rfc_vector(self):
        """RFC 7636 Appendix B. If this is wrong every verification is wrong together, so a
        self-consistent implementation would look fine and interoperate with nothing."""
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        self.assertEqual(_s256(verifier), "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")

    async def test_it_is_the_plain_sha256_base64url_without_padding(self):
        expected = base64.urlsafe_b64encode(
            hashlib.sha256(VERIFIER.encode()).digest()
        ).rstrip(b"=").decode()
        self.assertEqual(_s256(VERIFIER), expected)
        self.assertNotIn("=", _s256(VERIFIER))


class TestRedirectMatching(TestCase):
    async def test_an_exact_address_is_allowed(self):
        client, _ = await _client()
        self.assertTrue(client.allows_redirect(REDIRECT))

    async def test_a_prefix_is_not_enough(self):
        """The attack this exists to stop: `https://good.example.com.evil.test/` passing a
        check for `https://good.example.com`."""
        client, _ = await _client(redirects="https://good.example.com/cb")
        for hostile in (
            "https://good.example.com.evil.test/cb",
            "https://good.example.com/cb/../../evil",
            "https://good.example.com/cb?next=https://evil.test",
            "https://evil.test/cb",
        ):
            self.assertFalse(
                client.allows_redirect(hostile), f"{hostile} was accepted",
            )

    async def test_a_trailing_slash_is_a_different_address(self):
        client, _ = await _client(redirects="https://app.test/cb")
        self.assertFalse(client.allows_redirect("https://app.test/cb/"))

    async def test_a_loopback_address_matches_on_any_port(self):
        """A desktop client receives the callback on a port it is handed at sign-in. Matched
        exactly, it could never sign in — the live test used a fixed port and hid this."""
        client, _ = await _client(redirects="http://127.0.0.1/callback\nhttp://localhost/cb")
        self.assertTrue(client.allows_redirect("http://127.0.0.1:53127/callback"))
        self.assertTrue(client.allows_redirect("http://localhost:61000/cb"))
        # One machine under three names — a client switching spelling between releases must
        # not be locked out (Claude Code sent 127.0.0.1 for one release, localhost the next).
        self.assertTrue(client.allows_redirect("http://localhost:53127/callback"))
        self.assertTrue(client.allows_redirect("http://[::1]:53127/callback"))

    async def test_only_the_port_of_a_loopback_address_is_free(self):
        client, _ = await _client(redirects="http://127.0.0.1/callback\nhttps://app.test/cb")
        for refused in (
            "http://127.0.0.1:53127/other",        # another path
            "http://127.0.0.1:53127/callback?x=1",  # another query
            "https://127.0.0.1:53127/callback",    # another scheme
            "http://evil.test:53127/callback",     # not loopback
            "https://app.test:8443/cb",            # a port elsewhere is part of the address
            "http://127.0.0.1:notaport/callback",
        ):
            self.assertFalse(client.allows_redirect(refused), f"{refused} was accepted")

    async def test_several_addresses_may_be_registered(self):
        client, _ = await _client(redirects="https://a.test/cb\nhttps://b.test/cb\n")
        self.assertTrue(client.allows_redirect("https://a.test/cb"))
        self.assertTrue(client.allows_redirect("https://b.test/cb"))
        self.assertFalse(client.allows_redirect("https://c.test/cb"))


class TestClientAuthentication(TestCase):
    async def test_a_confidential_client_needs_its_secret(self):
        client, secret = await _client(is_public=False)
        self.assertTrue(secret, "a confidential client must be issued a secret")
        self.assertTrue(await client.authenticate(secret))
        self.assertFalse(await client.authenticate("wrong"))
        self.assertFalse(await client.authenticate(""))

    async def test_a_public_client_has_none_and_needs_none(self):
        """It proves itself with PKCE instead — a desktop app cannot keep a secret."""
        client, secret = await _client(is_public=True)
        self.assertIsNone(secret)
        self.assertTrue(await client.authenticate(None))

    async def test_the_secret_is_not_stored_in_the_clear(self):
        client, secret = await _client(is_public=False)
        self.assertNotEqual(client.client_secret_hash, secret)
        self.assertEqual(client.client_secret_hash, hash_secret(secret))
        self.assertIn("…", client.secret_hint or "")


class TestTokens(TestCase):
    async def _mint(self, resource="https://acme.test/mcp"):
        client, _ = await _client()
        user = await get_model("User").filter().first()
        return await get_model("McpAccessToken").mint(client.id, user.id, resource)

    async def test_tokens_carry_their_scheme(self):
        _, access, refresh = await self._mint()
        self.assertTrue(access.startswith(ACCESS_PREFIX))
        self.assertTrue(refresh.startswith(REFRESH_PREFIX))

    async def test_neither_half_is_stored_in_the_clear(self):
        record, access, refresh = await self._mint()
        self.assertEqual(record.token_hash, hash_secret(access))
        self.assertEqual(record.refresh_hash, hash_secret(refresh))
        self.assertNotIn(access, (record.token_hash, record.refresh_hash))

    async def test_a_valid_token_resolves_to_its_owner(self):
        record, access, _ = await self._mint()
        resolved = await get_model("McpAccessToken").resolve(access, "/mcp")
        self.assertEqual(resolved, record.user_id)

    async def test_activity_names_the_client_a_person_signed_in_through(self):
        """The person alone does not say which assistant did it — the activity entry for an
        OAuth call recorded no credential at all, so a connection could not be traced."""
        from fullfinity.engine.middleware import request_ctx
        from fullfinity.enterprise.mcp.routes import mcp

        snapshot = request_ctx.get()
        self.addCleanup(request_ctx.set, snapshot)
        record, access, _ = await self._mint()
        self.assertIsNotNone(await get_model("McpAccessToken").resolve(access, "/mcp"))

        await mcp._call_tool("list_models", {})
        entry = (await get_model("McpActivity").filter(tool="list_models").all())[-1]
        self.assertEqual(entry.client_id, record.client_id)
        self.assertIsNone(entry.api_key_id)

    async def test_the_audience_is_enforced(self):
        """A token minted for the MCP endpoint must not authenticate the rest of the API.

        Without this the OAuth flow would be a way to mint general-purpose session
        credentials, which is broader than what the person actually authorised.
        """
        _, access, _ = await self._mint(resource="https://acme.test/mcp")
        self.assertIsNotNone(await get_model("McpAccessToken").resolve(access, "/mcp"))
        for elsewhere in ("/api/query/Contact", "/api/execute/Contact/unlink", "/web/login"):
            self.assertIsNone(
                await get_model("McpAccessToken").resolve(access, elsewhere),
                f"a token bound to /mcp authenticated {elsewhere}",
            )

    async def test_the_audience_is_the_exact_path_not_a_prefix(self):
        _, access, _ = await self._mint(resource="https://acme.test/mcp")
        for elsewhere in ("/mcpanything", "/mcp-admin", "/mcpx/y"):
            self.assertIsNone(
                await get_model("McpAccessToken").resolve(access, elsewhere),
                f"a token bound to /mcp authenticated {elsewhere}",
            )

    async def test_a_token_with_no_audience_authenticates_nothing(self):
        """No recorded audience used to mean no audience check at all — a token good for the
        whole API."""
        record, access, _ = await self._mint()
        with elevate():
            await record.update(resource=None)
        for path in ("/mcp", "/api/query/Contact"):
            self.assertIsNone(await get_model("McpAccessToken").resolve(access, path), path)

    async def test_an_expired_token_is_refused(self):
        record, access, _ = await self._mint()
        with elevate():
            await record.update(expires_at=datetime.utcnow() - timedelta(seconds=1))
        self.assertIsNone(await get_model("McpAccessToken").resolve(access, "/mcp"))

    async def test_a_revoked_token_is_refused_immediately(self):
        """The reason these are opaque rather than signed: revocation takes effect now, not
        when the token would have expired."""
        record, access, _ = await self._mint()
        with elevate():
            await record.update(active=False)
        self.assertIsNone(await get_model("McpAccessToken").resolve(access, "/mcp"))

    async def test_revoking_the_client_refuses_its_tokens(self):
        record, access, _ = await self._mint()
        with elevate():
            client = await get_model("McpClient").filter(id=record.client_id).first()
            await client.update(active=False)
        self.assertIsNone(await get_model("McpAccessToken").resolve(access, "/mcp"))

    async def test_a_made_up_token_is_refused(self):
        self.assertIsNone(
            await get_model("McpAccessToken").resolve(ACCESS_PREFIX + "nonsense", "/mcp")
        )

    async def test_a_credential_of_another_scheme_is_not_tried(self):
        """An API key must not be resolvable here, and vice versa — the two stores are
        deliberately disjoint."""
        self.assertIsNone(await get_model("McpAccessToken").resolve("ff_something", "/mcp"))
        self.assertIsNone(await get_model("McpAccessToken").resolve("", "/mcp"))

    async def test_refreshing_rotates_both_halves(self):
        """A refresh token that never changes is a long-lived secret in a config file. Rotating
        means a theft surfaces: the victim's next refresh fails."""
        record, access, refresh = await self._mint()
        new_access, new_refresh = await record.rotate()

        self.assertNotEqual(new_access, access)
        self.assertNotEqual(new_refresh, refresh)
        # The old access token stops working the moment the new one exists.
        self.assertIsNone(await get_model("McpAccessToken").resolve(access, "/mcp"))
        self.assertIsNotNone(await get_model("McpAccessToken").resolve(new_access, "/mcp"))

    async def test_rotation_keeps_the_audience(self):
        record, _, _ = await self._mint(resource="https://acme.test/mcp")
        await record.rotate()
        refreshed = await get_model("McpAccessToken").filter(id=record.id).first()
        self.assertEqual(refreshed.resource, "https://acme.test/mcp")


class TestAuthCodes(TestCase):
    async def _code(self, **overrides):
        client, _ = await _client()
        user = await get_model("User").filter().first()
        values = dict(
            code_hash=hash_secret("thecode"),
            client=client.id,
            user=user.id,
            redirect_uri=REDIRECT,
            code_challenge=CHALLENGE,
            resource="https://acme.test/mcp",
            expires_at=datetime.utcnow() + timedelta(minutes=5),
        )
        values.update(overrides)
        return (await get_model("McpAuthCode").create(**values))[0]

    async def test_a_code_is_stored_hashed(self):
        entry = await self._code()
        self.assertEqual(entry.code_hash, hash_secret("thecode"))

    async def test_a_spent_code_is_marked_and_purged(self):
        entry = await self._code(consumed=True)
        await get_model("McpAuthCode").cron_purge()
        self.assertIsNone(await get_model("McpAuthCode").filter(id=entry.id).first())

    async def test_an_expired_code_is_purged(self):
        entry = await self._code(expires_at=datetime.utcnow() - timedelta(hours=2))
        await get_model("McpAuthCode").cron_purge()
        self.assertIsNone(await get_model("McpAuthCode").filter(id=entry.id).first())

    async def test_a_live_code_survives_the_purge(self):
        entry = await self._code()
        await get_model("McpAuthCode").cron_purge()
        self.assertIsNotNone(await get_model("McpAuthCode").filter(id=entry.id).first())


class _Form(dict):
    """A submitted form. `dict` already answers `.get`, which is all the endpoint asks of it."""


class _Request:
    """Just enough request for the token endpoint: it reads only the Authorization header,
    and only when the client did not put its credentials in the body."""

    def __init__(self, headers=None):
        self.headers = headers or {}


class TestCodeExchange(TestCase):
    """The exchange itself — where a stolen code either works or doesn't.

    Driven through the real endpoint methods rather than the models, because every check that
    matters here (single use, PKCE, client binding, redirect binding) lives in the endpoint.
    """

    async def _staged(self, is_public=True):
        from fullfinity.enterprise.mcp.routes.oauth import McpOAuthController

        client, secret = await _client(is_public=is_public)
        user = await get_model("User").filter().first()
        code = "code-" + str(client.id)
        await get_model("McpAuthCode").create(
            code_hash=hash_secret(code),
            client=client.id,
            user=user.id,
            redirect_uri=REDIRECT,
            code_challenge=CHALLENGE,
            resource="https://acme.test/mcp",
            expires_at=datetime.utcnow() + timedelta(minutes=5),
        )
        return McpOAuthController(), client, secret, code

    def _form(self, client, secret, code, **overrides):
        form = _Form({
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": VERIFIER,
            "redirect_uri": REDIRECT,
            "client_id": client.client_id,
        })
        if secret:
            form["client_secret"] = secret
        form.update(overrides)
        return form

    async def _exchange(self, controller, form):
        import json

        response = await controller._exchange_code(_Request(), form)
        return response.status_code, json.loads(bytes(response.body))

    async def test_a_correct_exchange_returns_a_usable_token(self):
        controller, client, secret, code = await self._staged()
        status, body = await self._exchange(controller, self._form(client, secret, code))

        self.assertEqual(status, 200, body)
        self.assertEqual(body["token_type"], "Bearer")
        self.assertTrue(body["access_token"].startswith(ACCESS_PREFIX))
        self.assertTrue(body["refresh_token"].startswith(REFRESH_PREFIX))
        self.assertGreater(body["expires_in"], 0)

        resolved = await get_model("McpAccessToken").resolve(body["access_token"], "/mcp")
        self.assertIsNotNone(resolved, "the freshly issued token does not authenticate")

    async def test_a_code_cannot_be_spent_twice(self):
        """A stolen code must be worthless the moment the real client has used it."""
        controller, client, secret, code = await self._staged()
        first, _ = await self._exchange(controller, self._form(client, secret, code))
        self.assertEqual(first, 200)

        second, body = await self._exchange(controller, self._form(client, secret, code))
        self.assertEqual(second, 400)
        self.assertEqual(body["error"], "invalid_grant")

    async def test_the_wrong_verifier_is_refused(self):
        """PKCE's whole purpose: an intercepted code is not redeemable without the verifier."""
        controller, client, secret, code = await self._staged()
        status, body = await self._exchange(
            controller, self._form(client, secret, code, code_verifier="b" * 64),
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid_grant")

    async def test_a_missing_verifier_is_refused(self):
        controller, client, secret, code = await self._staged()
        form = self._form(client, secret, code)
        form["code_verifier"] = ""
        status, body = await self._exchange(controller, form)
        self.assertEqual(status, 400)

    async def test_a_different_redirect_at_exchange_is_refused(self):
        """The redirect is bound to the code, so it cannot be changed between the two legs."""
        controller, client, secret, code = await self._staged()
        status, body = await self._exchange(
            controller, self._form(client, secret, code, redirect_uri="https://evil.test/cb"),
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid_grant")

    async def test_another_client_cannot_redeem_the_code(self):
        """A code issued to one client is not currency for another."""
        controller, client, secret, code = await self._staged()
        thief, thief_secret = await _client(is_public=False)

        form = self._form(client, secret, code)
        form["client_id"] = thief.client_id
        form["client_secret"] = thief_secret
        status, body = await self._exchange(controller, form)
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid_grant")

    async def test_a_confidential_client_with_a_wrong_secret_is_refused(self):
        controller, client, _ = (await self._staged(is_public=False))[:3]
        code = "code-" + str(client.id)
        status, body = await self._exchange(
            controller, self._form(client, "not-the-secret", code),
        )
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "invalid_client")

    async def test_an_expired_code_is_refused(self):
        controller, client, secret, code = await self._staged()
        with elevate():
            entry = await get_model("McpAuthCode").filter(code_hash=hash_secret(code)).first()
            await entry.update(expires_at=datetime.utcnow() - timedelta(seconds=1))
        status, body = await self._exchange(controller, self._form(client, secret, code))
        self.assertEqual(status, 400)

    async def test_a_malformed_verifier_is_refused(self):
        """RFC 7636: 43–128 unreserved characters. A short guessable one is not a verifier,
        whatever it hashes to."""
        controller, client, secret, code = await self._staged()
        with elevate():
            entry = await get_model("McpAuthCode").filter(code_hash=hash_secret(code)).first()
            await entry.update(code_challenge=_s256("short"))
        status, body = await self._exchange(
            controller, self._form(client, secret, code, code_verifier="short"),
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid_grant")

    async def test_a_token_request_for_another_resource_is_refused(self):
        """RFC 8707: the resource named at the token endpoint must be the one authorised."""
        controller, client, secret, code = await self._staged()
        status, body = await self._exchange(
            controller, self._form(client, secret, code, resource="https://evil.test/mcp"),
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid_target")

    async def test_the_authorised_resource_is_accepted_at_the_token_endpoint(self):
        controller, client, secret, code = await self._staged()
        status, body = await self._exchange(
            controller, self._form(client, secret, code, resource="https://ACME.test/mcp/"),
        )
        self.assertEqual(status, 200, body)

    async def test_a_refresh_for_another_resource_is_refused(self):
        import json

        controller, client, secret, code = await self._staged()
        _, issued = await self._exchange(controller, self._form(client, secret, code))
        form = _Form({
            "grant_type": "refresh_token",
            "refresh_token": issued["refresh_token"],
            "client_id": client.client_id,
            "resource": "https://evil.test/mcp",
        })
        response = await controller._refresh(_Request(), form)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(bytes(response.body))["error"], "invalid_target")

    async def test_the_token_response_is_never_cached(self):
        """A cached token response is a credential sitting in a proxy."""
        controller, client, secret, code = await self._staged()
        response = await controller._exchange_code(
            _Request(), self._form(client, secret, code),
        )
        self.assertEqual(response.headers.get("cache-control"), "no-store")


class TestDiscoveryMetadata(TestCase):
    """The chain a client walks to find the authorization server."""

    async def _json(self, coro):
        import json

        return json.loads(bytes((await coro).body))

    async def test_protected_resource_names_an_authorization_server(self):
        from fullfinity.enterprise.mcp.routes.oauth import McpOAuthController

        class _Req:
            base_url = "https://acme.test/"
            headers = {}

        body = await self._json(
            McpOAuthController().protected_resource_metadata(_Req())
        )
        self.assertTrue(body["resource"].endswith("/mcp"))
        self.assertTrue(body["authorization_servers"], "no authorization server advertised")

    async def test_authorization_server_metadata_declares_only_what_is_supported(self):
        from fullfinity.enterprise.mcp.routes.oauth import McpOAuthController

        class _Req:
            base_url = "https://acme.test/"
            headers = {}

        body = await self._json(
            McpOAuthController().authorization_server_metadata(_Req())
        )
        self.assertEqual(body["code_challenge_methods_supported"], ["S256"])
        self.assertIn("authorization_code", body["grant_types_supported"])
        self.assertIn("refresh_token", body["grant_types_supported"])
        # Absent on purpose — its absence is how a client learns to ask the person for a
        # client id rather than trying to register itself.
        self.assertNotIn("registration_endpoint", body)
        # RFC 9207: declared, because every authorization response carries `iss`.
        self.assertTrue(body["authorization_response_iss_parameter_supported"])

    async def test_the_path_specific_metadata_address_answers_the_same(self):
        """RFC 9728 §3.1 builds `/.well-known/oauth-protected-resource/mcp` for `/mcp`, and a
        client that skipped the challenge header tries that first."""
        from fullfinity.enterprise.mcp.routes.oauth import McpOAuthController

        class _Req:
            base_url = "https://acme.test/"
            headers = {}

        root = await self._json(McpOAuthController().protected_resource_metadata(_Req()))
        specific = await self._json(
            McpOAuthController().protected_resource_metadata_for_path(_Req())
        )
        self.assertEqual(root, specific)


class _AuthorizeRequest:
    """What the authorize endpoint reads off a request: the query (GET) or the form (POST)."""

    def __init__(self, query=None, form=None):
        self.query_params = dict(query or {})
        self._form = dict(form or {})
        from urllib.parse import urlencode

        from starlette.datastructures import URL
        # A real URL object, as a request carries: the sign-in redirect reads its path and query.
        self.url = URL("https://acme.test/oauth/mcp/authorize"
                       + (f"?{urlencode(self.query_params)}" if self.query_params else ""))
        self.base_url = "https://acme.test/"
        self.headers = {}
        self.cookies = {}

    async def form(self):
        return self._form


class TestAuthorizeConsent(TestCase):
    """Authorising is a decision made on a page — never a side effect of following a link.

    The attack the GET-mints version allowed: a registered client's authorize URL, sent to a
    signed-in user, came back with a code for THAT user's account without them seeing anything.
    These drive the real endpoint with only the session lookup, the group lookup and the page
    shell stubbed — each stub is a value the endpoint asks for, never a decision it makes.
    """

    async def setUp(self):
        self.client_rec, _ = await _client()
        with elevate():
            self.user = await get_model("User").filter().order_by("id ASC").first()
            self.integration = await get_model("Integration").filter(identifier="mcp").first()
        if not self.integration:
            self.skipTest("the MCP integration record is not seeded")
        await self._enable(True)

    async def _enable(self, on):
        with elevate():
            await self.integration.update(enabled=on)

    def _params(self, **overrides):
        params = {
            "response_type": "code",
            "client_id": self.client_rec.client_id,
            "redirect_uri": REDIRECT,
            "state": "xyz",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
        }
        params.update(overrides)
        return params

    def _controller(self, groups=("core_internal",), signed_in=True):
        from fullfinity.enterprise.mcp.routes.oauth import McpOAuthController

        controller = McpOAuthController()
        self.rendered = []
        user = self.user

        async def _signed_in(request):
            return (user, user.id) if signed_in else (None, None)

        async def _render_consent(request, who, ctx, token):
            self.rendered.append({"user": who, "ctx": ctx, "token": token})
            return "consent page"

        controller._signed_in = _signed_in
        controller._group_identifiers = lambda user_id: list(groups)
        controller._render_consent = _render_consent
        return controller

    async def _codes(self):
        with elevate():
            return await get_model("McpAuthCode").filter(client=self.client_rec.id).all()

    async def test_get_shows_the_consent_page_and_mints_no_code(self):
        response = await self._controller().authorize(_AuthorizeRequest(query=self._params()))
        self.assertEqual(response, "consent page", "GET did not render the consent page")
        self.assertEqual(len(self.rendered), 1)
        self.assertEqual(self.rendered[0]["ctx"]["client"].id, self.client_rec.id)
        self.assertEqual(await self._codes(), [], "a GET minted an authorization code")

    async def test_post_with_consent_mints_the_code_and_redirects(self):
        from fullfinity.enterprise.mcp.routes.oauth import consent_token

        params = self._params()
        form = dict(params, decision="allow", consent_token=consent_token(self.user.id, params))
        response = await self._controller().authorize_decision(_AuthorizeRequest(form=form))

        self.assertEqual(response.status_code, 303)
        location = response.headers["location"]
        self.assertTrue(location.startswith(REDIRECT + "?"), location)
        self.assertIn("code=", location)
        self.assertIn("state=xyz", location)
        # RFC 9207: the response names its issuer, so a client cannot be handed a code from a
        # different authorization server than the one it started with.
        self.assertIn("iss=", location)
        codes = await self._codes()
        self.assertEqual(len(codes), 1)
        self.assertEqual(codes[0].user_id, self.user.id)

    async def test_the_token_the_page_carries_is_accepted_end_to_end(self):
        """The token minted for the page IS the one the POST checks — not two that agree by luck."""
        params = self._params()
        controller = self._controller()
        await controller.authorize(_AuthorizeRequest(query=params))
        token = self.rendered[0]["token"]
        response = await controller.authorize_decision(
            _AuthorizeRequest(form=dict(params, decision="allow", consent_token=token))
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(len(await self._codes()), 1)

    async def test_post_without_a_consent_token_is_refused(self):
        """A form posted from anywhere but our own page — the cross-site variant of the attack."""
        form = dict(self._params(), decision="allow")
        response = await self._controller().authorize_decision(_AuthorizeRequest(form=form))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(await self._codes(), [])

    async def test_a_consent_token_for_another_account_is_refused(self):
        from fullfinity.enterprise.mcp.routes.oauth import consent_token

        params = self._params()
        form = dict(params, decision="allow", consent_token=consent_token(self.user.id + 9999, params))
        response = await self._controller().authorize_decision(_AuthorizeRequest(form=form))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(await self._codes(), [])

    async def test_a_consent_token_does_not_survive_a_changed_request(self):
        """The page showed one request; the POST must be that request — a swapped PKCE
        challenge (whose verifier the attacker holds) voids it."""
        from fullfinity.enterprise.mcp.routes.oauth import consent_token

        shown = self._params()
        token = consent_token(self.user.id, shown)
        swapped = self._params(code_challenge=_s256("b" * 64))
        response = await self._controller().authorize_decision(
            _AuthorizeRequest(form=dict(swapped, decision="allow", consent_token=token))
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(await self._codes(), [])

    async def test_an_expired_consent_token_is_refused(self):
        import time
        from fullfinity.enterprise.mcp.routes.oauth import CONSENT_TTL, consent_token

        params = self._params()
        stale = consent_token(self.user.id, params, issued=int(time.time()) - CONSENT_TTL - 5)
        response = await self._controller().authorize_decision(
            _AuthorizeRequest(form=dict(params, decision="allow", consent_token=stale))
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(await self._codes(), [])

    async def test_deny_sends_access_denied_and_mints_nothing(self):
        from fullfinity.enterprise.mcp.routes.oauth import consent_token

        params = self._params()
        form = dict(params, decision="deny", consent_token=consent_token(self.user.id, params))
        response = await self._controller().authorize_decision(_AuthorizeRequest(form=form))
        self.assertIn("error=access_denied", response.headers["location"])
        self.assertEqual(await self._codes(), [])

    async def test_disabled_mcp_refuses_both_legs(self):
        from fullfinity.enterprise.mcp.routes.oauth import consent_token

        await self._enable(False)
        params = self._params()
        get_response = await self._controller().authorize(_AuthorizeRequest(query=params))
        self.assertNotEqual(get_response, "consent page")
        self.assertIn("error=access_denied", get_response.headers["location"])

        form = dict(params, decision="allow", consent_token=consent_token(self.user.id, params))
        post_response = await self._controller().authorize_decision(_AuthorizeRequest(form=form))
        self.assertIn("error=access_denied", post_response.headers["location"])
        self.assertEqual(self.rendered, [])
        self.assertEqual(await self._codes(), [])

    async def test_a_portal_account_is_refused(self):
        """MCP is the backoffice's surface; a portal contact is not offered it."""
        from fullfinity.enterprise.mcp.routes.oauth import consent_token

        controller = self._controller(groups=("core_portal",))
        params = self._params()
        response = await controller.authorize(_AuthorizeRequest(query=params))
        self.assertIn("error=access_denied", response.headers["location"])

        form = dict(params, decision="allow", consent_token=consent_token(self.user.id, params))
        response = await controller.authorize_decision(_AuthorizeRequest(form=form))
        self.assertIn("error=access_denied", response.headers["location"])
        self.assertEqual(self.rendered, [])
        self.assertEqual(await self._codes(), [])

    async def test_no_session_is_sent_to_sign_in_without_a_code(self):
        response = await self._controller(signed_in=False).authorize(
            _AuthorizeRequest(query=self._params())
        )
        self.assertTrue(response.headers["location"].startswith("/login?next=%2Foauth%2Fmcp%2Fauthorize%3F"),
                        "the authorize request comes back as a local path, with its parameters")
        self.assertEqual(await self._codes(), [])

    async def test_an_unregistered_redirect_is_never_followed(self):
        response = await self._controller().authorize(
            _AuthorizeRequest(query=self._params(redirect_uri="https://evil.test/cb"))
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.rendered, [])

    async def test_the_page_names_the_client_and_posts_the_request_back(self):
        """The template itself: who is asking, what for, and a form carrying the exact request
        plus the consent token — without which the POST is refused."""
        from fullfinity.enterprise.mcp.routes.oauth import _consent_env

        params = self._params()
        html = _consent_env.get_template("mcp_consent.jinja").render(
            client_name="Test Assistant", account_name="Ada", account_email="ada@example.com",
            workspace="Acme", params=params, consent_token="tok123", redirect_host="claude.ai",
        )
        self.assertIn("Test Assistant", html)
        self.assertIn("ada@example.com", html)
        self.assertIn('method="post"', html)
        self.assertIn('name="consent_token" value="tok123"', html)
        self.assertIn(f'name="code_challenge" value="{CHALLENGE}"', html)
        self.assertIn('value="allow"', html)
        self.assertIn('value="deny"', html)


class TestStaffOnly(TestCase):
    async def test_only_internal_accounts_may_connect(self):
        from fullfinity.enterprise.mcp.services.session import may_connect

        self.assertTrue(may_connect(["core_internal"]))
        self.assertTrue(may_connect(["core_internal", "sales_user_group"]))
        self.assertFalse(may_connect(["core_portal"]))
        self.assertFalse(may_connect(["core_public"]))
        self.assertFalse(may_connect([]))
        self.assertFalse(may_connect(None))


class TestSignOutEverywhereReachesAssistants(TestCase):
    """A password change (or deactivation) ends every session the person holds — and an
    assistant's OAuth grant is one of them.

    Before: `User.sessions_revoked_at` ended browser sessions and refused older refresh tokens,
    but an MCP grant ignored it. Someone who had the password long enough to connect their own
    assistant kept the workspace after the victim reset it — and because every refresh rotates
    the pair and restarts its thirty days, for as long as they kept refreshing.
    """

    async def _staged(self):
        from fullfinity.engine.passwords import hash_password
        from fullfinity.enterprise.mcp.routes.oauth import McpOAuthController

        client, _ = await _client()
        with elevate():
            self.user = (await get_model("User").create(
                name="Grant Holder", email="grant.holder@example.com",
                hashed_password=hash_password("first-password-1")))[0]
        record, access, refresh = await get_model("McpAccessToken").mint(
            client.id, self.user.id, "https://acme.test/mcp",
        )
        # Connected a minute ago — before anything below revokes.
        with elevate():
            await record.update(issued_at=datetime.utcnow() - timedelta(minutes=1))
        return McpOAuthController(), client, record, access, refresh

    async def _refresh(self, controller, client, refresh):
        form = _Form({
            "grant_type": "refresh_token", "refresh_token": refresh,
            "client_id": client.client_id,
        })
        return await controller._refresh(_Request(), form)

    async def test_a_password_change_ends_the_assistant_connection(self):
        from fullfinity.engine.passwords import hash_password

        controller, client, record, access, refresh = await self._staged()
        self.assertIsNotNone(await get_model("McpAccessToken").resolve(access, "/mcp"))

        with elevate():
            await self.user.update(hashed_password=hash_password("second-password-2"))

        self.assertIsNone(
            await get_model("McpAccessToken").resolve(access, "/mcp"),
            "an assistant's access token outlived the password change",
        )
        response = await self._refresh(controller, client, refresh)
        self.assertEqual(response.status_code, 400, "the refresh token renewed after the change")

    async def test_a_connection_made_after_the_change_works(self):
        from fullfinity.engine.passwords import hash_password

        _, client, _, _, _ = await self._staged()
        with elevate():
            await self.user.update(hashed_password=hash_password("second-password-2"))
        _, fresh, _ = await get_model("McpAccessToken").mint(
            client.id, self.user.id, "https://acme.test/mcp",
        )
        self.assertEqual(await get_model("McpAccessToken").resolve(fresh, "/mcp"), self.user.id)

    async def test_a_deactivated_account_cannot_refresh(self):
        controller, client, _, _, refresh = await self._staged()
        with elevate():
            await self.user.update(active=False)
        response = await self._refresh(controller, client, refresh)
        self.assertEqual(response.status_code, 400, "a deactivated account's grant renewed")
