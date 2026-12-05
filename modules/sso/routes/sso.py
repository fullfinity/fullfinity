# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""SSO relying-party — "Continue with <provider>". Multi-provider, record-configured.

Every enabled IdentityProvider is a login button. The flow (per provider slug):
  /auth/sso/providers        -> [{slug,label,icon}] the login page renders buttons from
  /auth/sso/<slug>/login     -> redirect to the provider's authorize endpoint (state + PKCE)
  /auth/sso/<slug>/callback  -> exchange the code, verify identity (OIDC id_token via JWKS, or an
                                OAuth2 userinfo call), resolve/JIT the local user, mint a session.

Runs the SAME seat gate as password login, so SSO can't bypass the licensed-user cap.
"""
# outbound: interactive sign-in: reads the identity provider and changes nothing there, and a copy needs its users to sign in.
import base64
import hashlib
import hmac
import secrets
from datetime import timedelta
from urllib.parse import urlencode

from fastapi import Request, HTTPException
from fastapi.responses import RedirectResponse

from fullfinity.engine.base import Controller, route, get_model, t
from fullfinity.engine.models import elevate
from fullfinity.engine.config import get_config
from fullfinity.engine.Q import Q
from fullfinity.engine.context import env_ctx
from fullfinity.engine.controller import post_login_destination, safe_local_path

_STATE_TTL = 300  # seconds
# The browser that started a login carries this cookie back to the callback. The server-side state
# alone proves only that SOMEONE began a login, not that it was this browser: without the binding an
# attacker starts a login with their own account and hands the victim the callback URL, signing the
# victim into the attacker's account (login CSRF).
_BINDING_COOKIE = "sso_binding"
_BINDING_PATH = "/auth/sso"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def email_verified(claims) -> bool:
    """Whether the provider asserted that it verified the user's email. Only a literal boolean
    `true` counts — a missing claim, `false`, or a string is unverified."""
    return bool(claims) and claims.get("email_verified") is True


def _s256(verifier: str) -> str:
    """PKCE S256 code challenge = base64url(sha256(verifier)), no padding."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _safe_next(raw):
    """Validate a post-login redirect target — only a LOCAL, same-origin path is allowed, so a crafted
    `?next=` can never become an open redirect. Returns the path, or None if unsafe. The engine's
    one answer (`safe_local_path`), so password sign-in and SSO accept the same targets."""
    return safe_local_path(raw)


class SsoController(Controller):
    _name = "sso"

    async def _provider(self, slug: str):
        with elevate():
            return await get_model("IdentityProvider").filter(slug=slug, enabled=True, active=True).first()

    def _redirect_uri(self, request: Request, slug: str) -> str:
        host = request.headers.get("x-forwarded-host") or request.headers.get("host")
        scheme = request.headers.get("x-forwarded-proto", "https")
        return f"{scheme}://{host}/auth/sso/{slug}/callback" if host else ""

    @route("/auth/sso/providers", methods=["GET"], auth="public")
    async def providers(self, request: Request):
        """Enabled providers for the login page to render a button per entry."""
        with elevate():
            provs = await get_model("IdentityProvider").filter(
                enabled=True, active=True).order_by("sequence ASC", "id ASC").all()
        return {"providers": [
            {"slug": p.slug, "label": p.display_label(), "icon": p.icon or None} for p in provs]}

    @route("/auth/sso/{slug}/login", methods=["GET"], auth="public")
    async def login(self, request: Request, slug: str):
        provider = await self._provider(slug)
        if not provider:
            raise HTTPException(status_code=404, detail="Unknown login provider")
        ep = await provider.resolved_endpoints()
        redirect_uri = self._redirect_uri(request, slug)
        if not (ep["authorize_url"] and provider.client_id and redirect_uri):
            raise HTTPException(status_code=400, detail="This login provider is not fully configured")

        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        nonce = secrets.token_urlsafe(16)
        binding = secrets.token_urlsafe(32)
        await env_ctx.get().valstore("sso").set(
            f"state:{state}",
            {"verifier": verifier, "nonce": nonce, "slug": slug, "binding": _digest(binding),
             "next": _safe_next(request.query_params.get("next"))},
            ttl=_STATE_TTL)
        params = {
            "response_type": "code",
            "client_id": provider.client_id,
            "redirect_uri": redirect_uri,
            "scope": ep["scopes"],
            "state": state,
        }
        if ep["type"] == "OIDC":
            params["nonce"] = nonce
        if provider.is_public:
            params["code_challenge"] = _s256(verifier)
            params["code_challenge_method"] = "S256"
        resp = RedirectResponse(f"{ep['authorize_url']}?{urlencode(params)}", status_code=302)
        from fullfinity.engine.api.auth import get_cookie_settings
        cookie = {**get_cookie_settings(), "max_age": _STATE_TTL, "path": _BINDING_PATH}
        resp.set_cookie(_BINDING_COOKIE, value=binding, **cookie)
        return resp

    async def _consume_state(self, request: Request, slug: str, state):
        """The saved login state for `state`, consumed exactly once and only by the browser that
        started it. Raises 400 otherwise."""
        store = env_ctx.get().valstore("sso")
        saved = await store.get(f"state:{state}") if state else None
        # `delete` reports how many keys it removed: of two concurrent callbacks with one state,
        # exactly one sees 1, so a state is single-use even under a race.
        if not saved or await store.delete(f"state:{state}") != 1:
            raise HTTPException(status_code=400, detail="invalid_state")
        if saved.get("slug") != slug:
            raise HTTPException(status_code=400, detail="invalid_state")
        binding = request.cookies.get(_BINDING_COOKIE) or ""
        expected = saved.get("binding") or ""
        if not (binding and expected and hmac.compare_digest(_digest(binding), expected)):
            raise HTTPException(status_code=400, detail="invalid_state")
        return saved

    @route("/auth/sso/{slug}/callback", methods=["GET"], auth="public")
    async def callback(self, request: Request, slug: str):
        import httpx

        provider = await self._provider(slug)
        if not provider:
            raise HTTPException(status_code=404, detail="Unknown login provider")
        qp = request.query_params
        if qp.get("error"):
            raise HTTPException(status_code=400, detail=qp.get("error"))
        code, state = qp.get("code"), qp.get("state")
        if not code:
            raise HTTPException(status_code=400, detail="invalid_state")
        saved = await self._consume_state(request, slug, state)

        ep = await provider.resolved_endpoints()
        redirect_uri = self._redirect_uri(request, slug)
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": provider.client_id,
        }
        if provider.is_public:
            data["code_verifier"] = saved["verifier"]
        if provider.client_secret:
            data["client_secret"] = provider.client_secret
        try:
            async with httpx.AsyncClient(timeout=30.0) as http:
                token_resp = await http.post(ep["token_url"], data=data,
                                             headers={"Accept": "application/json"})
                tokens = token_resp.json()
        except Exception:
            raise HTTPException(status_code=502, detail="Unable to reach the identity provider")

        if ep["type"] == "OIDC":
            issuer, subject, email, claims = await self._identity_from_oidc(
                provider, ep, tokens, saved.get("nonce"))
        else:
            issuer, subject, email, claims = await self._identity_from_oauth2(provider, ep, tokens)

        if not subject:
            raise HTTPException(status_code=400, detail="The provider returned no user identity")
        self._check_email_domain(provider, email, claims)

        user = await self._resolve_user(provider, issuer, subject, email, claims)
        if not user:
            raise HTTPException(status_code=403, detail=t("No account is linked to this identity."))

        await provider.apply_identity_claims(user, claims)

        from fullfinity.engine.api.auth import _enforce_login_seat_limit
        await _enforce_login_seat_limit(user)
        resp = self._issue_local_session(user, _safe_next(saved.get("next")))
        resp.delete_cookie(_BINDING_COOKIE, path=_BINDING_PATH)
        return resp

    def _check_email_domain(self, provider, email, claims):
        """Enforce the provider's email-domain allowlist. A domain allowlist is only as good as the
        address it reads: an unverified one is whatever the user typed at the provider, so while
        an allowlist is set an unverified address admits nobody."""
        if not provider.email_allowed(email or ""):
            raise HTTPException(status_code=403, detail=t("Your email domain is not permitted here."))
        if provider.allowed_email_domains and not email_verified(claims):
            raise HTTPException(status_code=403, detail=t(
                "This sign-in provider has not verified your email address, so it can't be used "
                "to sign in here."))

    async def _identity_from_oidc(self, provider, ep, tokens, expected_nonce):
        import httpx
        from jose import jwt, JWTError

        id_token = tokens.get("id_token")
        if not id_token:
            raise HTTPException(status_code=400, detail=tokens.get("error", "token exchange failed"))
        try:
            async with httpx.AsyncClient(timeout=30.0) as http:
                jwks = (await http.get(ep["jwks_url"])).json()
            claims = jwt.decode(id_token, jwks, algorithms=["RS256", "RS384", "RS512"],
                                audience=provider.client_id, issuer=ep["issuer"] or None,
                                options={"verify_aud": bool(provider.client_id),
                                         "verify_iss": bool(ep["issuer"])})
        except JWTError as exc:
            raise HTTPException(status_code=401, detail=f"invalid id_token: {exc}")
        # login() always sends a nonce for OIDC, so one must come back, unchanged.
        if not (expected_nonce and isinstance(claims.get("nonce"), str)
                and hmac.compare_digest(claims["nonce"], expected_nonce)):
            raise HTTPException(status_code=401, detail="nonce mismatch")
        return ep["issuer"] or provider.slug, claims.get("sub"), claims.get("email"), claims

    async def _identity_from_oauth2(self, provider, ep, tokens):
        import httpx

        access = tokens.get("access_token")
        if not access or not ep["userinfo_url"]:
            raise HTTPException(status_code=400, detail=tokens.get("error", "token exchange failed"))
        try:
            async with httpx.AsyncClient(timeout=30.0) as http:
                info = (await http.get(ep["userinfo_url"],
                                       headers={"Authorization": f"Bearer {access}",
                                                "Accept": "application/json"})).json()
        except Exception:
            raise HTTPException(status_code=502, detail="Unable to read the user profile")
        subject = str(info.get("sub") or info.get("id") or "")
        email = info.get("email")
        return provider.slug, subject or None, email, info

    async def _resolve_user(self, provider, issuer, subject, email, claims):
        """Resolve the external identity to a local user: an existing link (provider + subject) → an
        existing local user by email, linked now — ONLY when the provider verified that email and is
        trusted to (`link_by_verified_email`) → JIT-provision (only when the provider allows it).

        An email is just a string the user typed at the provider unless the provider says it
        verified it. Linking on an unverified one hands any local account — the administrator's
        included — to whoever registers that address at the provider. So an existing account that
        is not linked yet and cannot be linked safely is refused, never linked and never
        duplicated by JIT."""
        # Before anything else, linked accounts included: a provider anyone can register at (a
        # hosted workspace's Fullfinity ID) admits only the organization that owns the workspace.
        # Without this, any Fullfinity ID account auto-created a user in ANY managed workspace —
        # and the first one through became its administrator.
        if not await provider.admits_organizations(claims):
            raise HTTPException(status_code=403, detail=t(
                "This workspace is only open to members of its organization."))
        SsoIdentity = get_model("SsoIdentity")
        User = get_model("User")
        with elevate():
            ident = await SsoIdentity.filter(provider=provider.id, subject=subject).first()
            if ident:
                await ident.fetch_related("user")
                return ident.user
            if email:
                local = await User.filter(email=email).first()
                if local:
                    if not (provider.link_by_verified_email and email_verified(claims)):
                        raise HTTPException(status_code=403, detail=t(
                            "An account with this email address already exists here. Sign in "
                            "with your password instead."))
                    await SsoIdentity.create(user=local.id, provider=provider.id,
                                             issuer=issuer, subject=subject, email=email)
                    return local
            if email and provider.jit_provision:
                name = (claims or {}).get("name") or email.split("@", 1)[0]
                user = (await User.create(name=name, email=email, state="Activated", active=True))[0]
                await SsoIdentity.create(user=user.id, provider=provider.id,
                                         issuer=issuer, subject=subject, email=email)
                await self._assign_jit_groups(provider, user)
                return user
        return None

    async def _assign_jit_groups(self, provider, user):
        """Assign the group for a JIT-provisioned SSO user.

        **Bootstrap admin** (`jit_bootstrap_admin`, default OFF; the Fullfinity ID provider sets it): on a workspace with no human admin
        yet, the first user through this provider becomes the owner/admin. Keyed on 'is anyone in
        charge yet?' (absence of a human admin), NOT a headcount — robust to pre-seeded staff/demo
        accounts. Right for a single-tenant instance whose owner signs in with their own IdP. A
        PUBLIC provider (an app store, where strangers can authenticate) turns it OFF, so a visitor
        can never be bootstrapped to administrator.

        **Explicit `jit_default_group` REPLACES** the user's groups instead of appending: `User.create`
        has already applied the Default User Template's groups, so appending would leave an external
        customer carrying the template's internal groups — and therefore ERP access — on top of their
        portal group. When an admin names the group for this provider, that is their exact membership.
        """
        Group = get_model("Group")
        User = get_model("User")
        await provider.fetch_related("jit_default_group")

        if provider.jit_bootstrap_admin:
            has_admin = await User.filter(
                Q(active=True) & ~Q(id__in=[1, 2, 3, 4]) & Q(groups__identifier="core_admin")).count()
            if not has_admin:
                grp = await Group.filter(identifier="core_admin").first()
                if grp:
                    await user.update(groups=[["link", [grp.id]]])
                return

        if provider.jit_default_group:
            await user.update(groups=[["set", [provider.jit_default_group.id]]])
        else:
            grp = await Group.filter(identifier="core_user").first()
            if grp:
                await user.update(groups=[["link", [grp.id]]])

    def _issue_local_session(self, user, next_url=None):
        """Mint a normal local session (same tokens/cookies as password login) → where this user goes
        after signing in (`post_login_destination`: staff to `next` or the app, a customer to `next`
        or the customer home — never the app)."""
        from fullfinity.engine.api.auth import (
            create_access_token, create_refresh_token, store_auth_session,
            get_cookie_settings, current_session_db,
        )
        access_hours = int(get_config("ACCESS_TOKEN_EXPIRE_HOURS"))
        access = create_access_token(data={"sub": str(user.id)},
                                     expires_delta=timedelta(hours=access_hours))
        refresh = create_refresh_token(
            data={"sub": str(user.id), "db": current_session_db()},
            expires_delta=timedelta(days=int(get_config("REFRESH_TOKEN_EXPIRE_DAYS"))))
        store_auth_session(access, user.id, current_session_db(), access_hours * 3600)
        resp = RedirectResponse(post_login_destination(user.id, next_url), status_code=302)
        cookies = get_cookie_settings()
        resp.set_cookie("access_token", value=access, **cookies)
        resp.set_cookie("refresh_token", value=refresh, **cookies)
        return resp
