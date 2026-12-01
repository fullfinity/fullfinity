# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""The reusable SSO relying party: providers are records (presets resolve endpoints), an external
identity resolves to a local user (link → email-match → JIT), the email allowlist is enforced, and the
first JIT user of an admin-less workspace becomes the owner."""
from urllib.parse import parse_qs, urlparse

from fastapi import HTTPException

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.sso.routes.sso import SsoController, _safe_next, _BINDING_COOKIE

_VERIFIED = {"email_verified": True}


class TestSafeNext(TestCase):
    def test_only_local_paths_pass(self):
        self.assertEqual(_safe_next("/apps/demo"), "/apps/demo")
        self.assertEqual(_safe_next("/apps/signin?next=/apps"), "/apps/signin?next=/apps")
        for bad in (None, "", "//evil.com", "https://evil.com", "http://x", "/\\evil", "javascript:alert(1)"):
            self.assertIsNone(_safe_next(bad), f"{bad!r} must be rejected as an open redirect")


class SsoTestBase(TestCase):
    async def _provider(self, **kw):
        vals = dict(name="Test IdP", slug="test", preset="Custom", provider_type="OIDC",
                    issuer="https://id.example.com", authorize_url="https://id.example.com/authorize",
                    token_url="https://id.example.com/token", jwks_url="https://id.example.com/jwks",
                    client_id="cid", is_public=True)
        vals.update(kw)
        return (await get_model("IdentityProvider").create(**vals))[0]


class TestPresets(SsoTestBase):
    async def test_google_preset_resolves_endpoints_without_network(self):
        p = await self._provider(slug="google", preset="Google", issuer="", authorize_url="",
                                 token_url="", jwks_url="")
        ep = await p.resolved_endpoints()
        self.assertEqual(ep["type"], "OIDC")
        self.assertEqual(ep["authorize_url"], "https://accounts.google.com/o/oauth2/v2/auth")
        self.assertEqual(ep["token_url"], "https://oauth2.googleapis.com/token")
        self.assertIn("openid", ep["scopes"])

    async def test_fullfinity_id_preset_derives_from_issuer(self):
        p = await self._provider(slug="fullfinity", preset="Fullfinity ID",
                                 issuer="https://fullfinity.com", authorize_url="",
                                 token_url="", jwks_url="")
        ep = await p.resolved_endpoints()
        self.assertEqual(ep["authorize_url"], "https://fullfinity.com/oauth/authorize")
        self.assertEqual(ep["token_url"], "https://fullfinity.com/oauth/token")
        self.assertEqual(ep["jwks_url"], "https://fullfinity.com/.well-known/jwks.json")

    def test_email_allowlist(self):
        prov = get_model("IdentityProvider")(allowed_email_domains="acme.com, acme.io")
        self.assertTrue(prov.email_allowed("jo@acme.com"))
        self.assertTrue(prov.email_allowed("jo@ACME.IO"))
        self.assertFalse(prov.email_allowed("jo@evil.com"))
        # Blank allowlist = allow all.
        self.assertTrue(get_model("IdentityProvider")(allowed_email_domains="").email_allowed("x@any.com"))


class TestFullfinitySeed(SsoTestBase):
    async def test_ensure_fullfinity_provider_upserts_and_gates_on_issuer(self):
        IdentityProvider = get_model("IdentityProvider")
        # Configured → an enabled Fullfinity provider record (replaces OIDC_CLIENT_* env).
        p = await IdentityProvider.ensure_fullfinity_provider(
            "https://fullfinity.com", "fullfinity-saas-tenants", is_public=True, jit=True)
        self.assertEqual(p.slug, "fullfinity")
        self.assertTrue(p.enabled)
        self.assertTrue(p.is_public)
        self.assertEqual(p.preset, "Fullfinity ID")
        self.assertEqual(await IdentityProvider.filter(slug="fullfinity").count(), 1)

        # Idempotent upsert (same slug, updated values), not a duplicate.
        p2 = await IdentityProvider.ensure_fullfinity_provider(
            "https://fullfinity.com", "fullfinity-saas-tenants")
        self.assertEqual(p2.id, p.id)
        self.assertEqual(await IdentityProvider.filter(slug="fullfinity").count(), 1)

        # No issuer/client → seeded but DISABLED (no broken button on an unconfigured control plane).
        p3 = await IdentityProvider.ensure_fullfinity_provider("", "")
        self.assertEqual(p3.id, p.id)
        self.assertFalse(p3.enabled)


class TestIdentityResolution(SsoTestBase):
    async def test_links_existing_user_by_email_then_resolves_by_subject(self):
        User = get_model("User")
        SsoIdentity = get_model("SsoIdentity")
        provider = await self._provider(link_by_verified_email=True)
        user = (await User.create(name="Jo", email="jo@acme.com", state="Activated", active=True))[0]
        ctrl = SsoController()

        # First login: no link yet → matched by a VERIFIED email at a trusted provider, link created.
        resolved = await ctrl._resolve_user(provider, "https://id.example.com", "sub-1",
                                            "jo@acme.com", {"name": "Jo", **_VERIFIED})
        self.assertEqual(resolved.id, user.id)
        self.assertEqual(await SsoIdentity.filter(provider=provider.id, subject="sub-1").count(), 1)

        # Second login: resolves by the stored subject even if the email later differs.
        again = await ctrl._resolve_user(provider, "https://id.example.com", "sub-1",
                                         "different@acme.com", {})
        self.assertEqual(again.id, user.id)

    async def test_no_jit_when_disabled_returns_none(self):
        provider = await self._provider(jit_provision=False)
        resolved = await SsoController()._resolve_user(
            provider, "https://id.example.com", "sub-x", "new@acme.com", {"name": "New"})
        self.assertIsNone(resolved)  # unknown identity + JIT off → no account

    async def test_jit_first_user_is_not_made_admin_by_default(self):
        # Granting administrator through SSO is a choice made on the provider — never a
        # default nobody saw (fullfinity-core#48).
        User = get_model("User")
        provider = await self._provider(jit_provision=True)
        self.assertFalse(provider.jit_bootstrap_admin)
        resolved = await SsoController()._resolve_user(
            provider, "https://id.example.com", "first-sub", "first@acme.com", {"name": "First"})
        self.assertIsNotNone(resolved)
        resolved = await User.filter(id=resolved.id).prefetch_related("groups").first()
        self.assertFalse(any(g.identifier == "core_admin" for g in (resolved.groups or [])))

    async def test_fullfinity_id_provider_bootstraps_its_owner(self):
        provider = await get_model("IdentityProvider").ensure_fullfinity_provider(
            "https://id.example.com", "cid", organization_reference="org-1")
        self.assertTrue(provider.jit_bootstrap_admin)

    async def test_jit_first_user_becomes_admin(self):
        User = get_model("User")
        provider = await self._provider(jit_provision=True, jit_bootstrap_admin=True)
        resolved = await SsoController()._resolve_user(
            provider, "https://id.example.com", "owner-sub", "owner@acme.com", {"name": "Owner"})
        self.assertIsNotNone(resolved)
        resolved = await User.filter(id=resolved.id).prefetch_related("groups").first()
        self.assertTrue(any(g.identifier == "core_admin" for g in (resolved.groups or [])),
                        "the first JIT user of an admin-less workspace must be the owner/admin")

    async def test_public_provider_never_bootstraps_admin_and_group_is_exact(self):
        """A PUBLIC provider (an app store, where strangers can authenticate) must NEVER mint an
        administrator — not even on an admin-less workspace — and an explicit `jit_default_group` is
        the user's EXACT membership, so the Default User Template's internal groups can't ride along
        and hand an external customer ERP access."""
        User = get_model("User")
        portal = await get_model("Group").filter(identifier="core_portal").first()
        provider = await self._provider(
            slug="store-idp", jit_provision=True, jit_bootstrap_admin=False,
            jit_default_group=portal.id)
        resolved = await SsoController()._resolve_user(
            provider, "https://id.example.com", "buyer-sub", "buyer@acme.com", {"name": "Buyer"})
        self.assertIsNotNone(resolved)
        resolved = await User.filter(id=resolved.id).prefetch_related("groups").first()
        idents = {g.identifier for g in (resolved.groups or [])}
        self.assertEqual(
            idents, {"core_portal"},
            f"a store buyer must be exactly core_portal (no internal/admin), got {idents}")


class TestEmailLinkingRequiresVerification(SsoTestBase):
    """An email at the provider is whatever the user typed there unless the provider says it
    verified it. Linking an existing local account on such an email hands that account — the
    administrator's included — to anyone who registers the address at the provider."""

    async def _victim(self, email):
        return (await get_model("User").create(
            name="Victim", email=email, state="Activated", active=True))[0]

    async def _assert_refused(self, provider, email, claims):
        SsoIdentity = get_model("SsoIdentity")
        with self.assertRaises(HTTPException) as cm:
            await SsoController()._resolve_user(
                provider, "https://id.example.com", "attacker-sub", email, claims)
        self.assertEqual(cm.exception.status_code, 403)
        self.assertEqual(
            await SsoIdentity.filter(provider=provider.id, subject="attacker-sub").count(), 0,
            "a refused sign-in must not leave a link behind")

    async def test_unverified_email_never_links_an_existing_account(self):
        await self._victim("boss@acme.com")
        provider = await self._provider(link_by_verified_email=True)
        await self._assert_refused(provider, "boss@acme.com", {"name": "Mallory"})
        await self._assert_refused(provider, "boss@acme.com", {"email_verified": False})
        await self._assert_refused(provider, "boss@acme.com", {"email_verified": "true"})

    async def test_verified_email_at_an_untrusted_provider_does_not_link(self):
        await self._victim("boss2@acme.com")
        provider = await self._provider(slug="untrusted")  # link_by_verified_email defaults off
        await self._assert_refused(provider, "boss2@acme.com", _VERIFIED)

    async def test_jit_never_duplicates_an_existing_unlinkable_account(self):
        await self._victim("boss3@acme.com")
        provider = await self._provider(slug="jit-idp", jit_provision=True)
        await self._assert_refused(provider, "boss3@acme.com", {})
        self.assertEqual(await get_model("User").filter(email="boss3@acme.com").count(), 1)

    async def test_existing_link_still_resolves_without_verification(self):
        User, SsoIdentity = get_model("User"), get_model("SsoIdentity")
        provider = await self._provider(slug="linked-idp")
        user = await self._victim("linked@acme.com")
        await SsoIdentity.create(user=user.id, provider=provider.id, issuer="https://id.example.com",
                                 subject="known-sub", email="linked@acme.com")
        resolved = await SsoController()._resolve_user(
            provider, "https://id.example.com", "known-sub", "linked@acme.com", {})
        self.assertEqual(resolved.id, user.id)

    def test_domain_allowlist_only_admits_a_verified_address(self):
        prov = get_model("IdentityProvider")(allowed_email_domains="acme.com")
        ctrl = SsoController()
        ctrl._check_email_domain(prov, "jo@acme.com", _VERIFIED)
        for claims in ({}, {"email_verified": False}):
            with self.assertRaises(HTTPException):
                ctrl._check_email_domain(prov, "jo@acme.com", claims)
        with self.assertRaises(HTTPException):
            ctrl._check_email_domain(prov, "jo@evil.com", _VERIFIED)


class TestWorkspaceOpenOnlyToItsOrganization(SsoTestBase):
    """A hosted workspace's Fullfinity ID provider has JIT on, and anyone can create a Fullfinity
    ID account — so any stranger got a user in ANY managed workspace (the first one through, its
    administrator). A provider restricted to an organization admits only its members, on every
    sign-in, already-linked accounts included."""

    _OWNER_ORG = [{"id": 7, "reference": "ORG-OWNER", "name": "Owner Co", "role": "Owner"}]
    _OTHER_ORG = [{"id": 9, "reference": "ORG-OTHER", "name": "Elsewhere", "role": "Owner"}]

    async def test_a_stranger_gets_no_account(self):
        from fastapi import HTTPException

        provider = await self._provider(slug="ws1", jit_provision=True, required_organization="ORG-OWNER")
        with self.assertRaises(HTTPException) as caught:
            await SsoController()._resolve_user(provider, "https://id.example.com", "stranger",
                                                "stranger@x.com", {"organizations": self._OTHER_ORG})
        self.assertEqual(caught.exception.status_code, 403)
        self.assertFalse(await get_model("User").filter(email="stranger@x.com").exists())

    async def test_a_member_of_the_owning_organization_gets_in(self):
        provider = await self._provider(slug="ws2", jit_provision=True, required_organization="ORG-OWNER")
        resolved = await SsoController()._resolve_user(provider, "https://id.example.com", "member",
                                                       "member@x.com", {"organizations": self._OWNER_ORG})
        self.assertIsNotNone(resolved)

    async def test_leaving_the_organization_ends_access_even_when_linked(self):
        from fastapi import HTTPException

        provider = await self._provider(slug="ws3", required_organization="ORG-OWNER")
        user = (await get_model("User").create(name="Left", email="left@x.com"))[0]
        await get_model("SsoIdentity").create(user=user.id, provider=provider.id,
                                              issuer="https://id.example.com", subject="left",
                                              email="left@x.com")
        with self.assertRaises(HTTPException):
            await SsoController()._resolve_user(provider, "https://id.example.com", "left",
                                                "left@x.com", {"organizations": []})


class TestManagedLoginAdmitsTheWorkspaceOrganization(SsoTestBase):
    """On a hosted workspace the managed Fullfinity ID provider takes its organization from what
    onboarding recorded — no per-workspace setting to forget."""

    async def asyncSetUp_saas(self, reference):
        from fullfinity.engine import config

        had, previous = "FULLFINITY_SAAS" in config.GLOBAL_CONFIG, config.GLOBAL_CONFIG.get("FULLFINITY_SAAS")
        config.GLOBAL_CONFIG["FULLFINITY_SAAS"] = True
        self.addCleanup(lambda: config.GLOBAL_CONFIG.__setitem__("FULLFINITY_SAAS", previous) if had
                        else config.GLOBAL_CONFIG.pop("FULLFINITY_SAAS", None))
        await get_model("Params").create(name="saas_workspace_organization", value=reference)

    async def test_a_stranger_cannot_join_a_hosted_workspace(self):
        from fastapi import HTTPException

        await self.asyncSetUp_saas("ORG-OWNER")
        provider = await self._provider(slug="managed", preset="Fullfinity ID", jit_provision=True)
        with self.assertRaises(HTTPException):
            await SsoController()._resolve_user(
                provider, "https://id.example.com", "anyone", "anyone@x.com",
                {"organizations": [{"reference": "ORG-OTHER"}]})

    async def test_the_owning_organization_gets_in(self):
        await self.asyncSetUp_saas("ORG-OWNER")
        provider = await self._provider(slug="managed2", preset="Fullfinity ID", jit_provision=True)
        resolved = await SsoController()._resolve_user(
            provider, "https://id.example.com", "member2", "member2@x.com",
            {"organizations": [{"reference": "ORG-OWNER"}]})
        self.assertIsNotNone(resolved)


class _Req:
    def __init__(self, cookies=None, query=None):
        self.headers = {"host": "erp.example.com", "x-forwarded-proto": "https"}
        self.query_params = query or {}
        self.cookies = cookies or {}


class TestLoginState(SsoTestBase):
    """The login state is stored (the store is async), consumed once, and bound to the browser
    that started the login, so a callback URL handed to someone else signs nobody in."""

    async def _start(self, slug):
        resp = await SsoController().login(_Req(), slug)
        state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
        cookie_header = next(v.decode() for k, v in resp.raw_headers
                             if k.decode().lower() == "set-cookie" and v.decode().startswith(_BINDING_COOKIE))
        binding = cookie_header.split(";", 1)[0].split("=", 1)[1]
        return state, binding, cookie_header.lower()

    async def test_state_is_saved_and_cookie_is_httponly_lax(self):
        await self._provider(slug="st1")
        state, binding, header = await self._start("st1")
        saved = await env_ctx.get().valstore("sso").get(f"state:{state}")
        self.assertIsNotNone(saved, "login must actually persist its state")
        self.assertIn("httponly", header)
        self.assertIn("samesite=lax", header)
        self.assertTrue(binding)
        self.assertNotIn(binding, str(saved), "the server keeps only a digest of the binding")

    async def test_callback_state_needs_the_starting_browser_and_is_single_use(self):
        await self._provider(slug="st2")
        ctrl = SsoController()
        state, binding, _ = await self._start("st2")

        # Another browser (no / wrong binding cookie) — the login-CSRF case — is refused …
        for cookies in ({}, {_BINDING_COOKIE: "forged"}):
            state_x, _, _ = await self._start("st2")
            with self.assertRaises(HTTPException) as cm:
                await ctrl._consume_state(_Req(cookies=cookies), "st2", state_x)
            self.assertEqual(cm.exception.status_code, 400)

        # … the starting browser gets its state back, exactly once.
        saved = await ctrl._consume_state(_Req(cookies={_BINDING_COOKIE: binding}), "st2", state)
        self.assertEqual(saved["slug"], "st2")
        with self.assertRaises(HTTPException):
            await ctrl._consume_state(_Req(cookies={_BINDING_COOKIE: binding}), "st2", state)

    async def test_state_for_another_provider_is_refused(self):
        await self._provider(slug="st3")
        state, binding, _ = await self._start("st3")
        with self.assertRaises(HTTPException):
            await SsoController()._consume_state(_Req(cookies={_BINDING_COOKIE: binding}), "other", state)
