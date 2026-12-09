# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The OAuth 2.1 authorization server, and the metadata that lets a client find it.

This install is both the authorization server and the resource server, which is what makes
the whole thing small: there is no signing key to publish and no relying party to verify a
token without calling back — the MCP endpoint looks a presented token up.

The discovery chain the specification requires, in the order a client walks it:

  1. an unauthenticated call to `/mcp` answers **401 with a `WWW-Authenticate` header**
     naming the protected-resource metadata (that half lives in `routes/mcp.py`),
  2. `/.well-known/oauth-protected-resource` names this authorization server,
  3. `/.well-known/oauth-authorization-server` names these endpoints,
  4. the client sends the user here to authorise, then exchanges the code for tokens.

**Authorising is a decision the person makes on a page, never a side effect of a link.** `GET
/oauth/mcp/authorize` only SHOWS what is being asked — which assistant, which account, what it
will be able to do — and the code is minted by the `POST` that page sends. Were the GET to mint,
any signed-in user who followed a crafted link would silently hand a token for their own account
to whichever registered client the link named. The POST carries a signed consent token bound to
the account and to the exact request shown, so a form posted from anywhere else — another
tenant on the same site included, where a `SameSite=Lax` cookie still rides along — is refused.

**Dynamic Client Registration is deliberately absent.** It is a SHOULD, not a MUST, and the
alternative the specification names — a client id and secret entered by the person connecting —
is exactly what the assistants that matter offer. An administrator registers the client under
Integrations; nothing here mints a client for an anonymous caller.
"""
import hashlib
import hmac
import base64
import os
import secrets
import time
from datetime import datetime
from urllib.parse import quote, urlencode

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.base import *
from fullfinity.engine.config import require_secret
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.jinja_filters import install_translation_global

from ..models.oauth import CODE_TTL, hash_secret
from ..services.session import is_enabled, may_connect

_template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates", "consent")
_consent_env = install_translation_global(
    Environment(loader=FileSystemLoader(_template_dir), autoescape=True)
)

# How long the consent page stays answerable. Long enough to read it; short enough that a
# token lifted from a page someone walked away from is not worth much.
CONSENT_TTL = 600

# The authorize parameters the consent page carries back, and therefore the ones its consent
# token is bound to. Changing any of them between the page and the POST voids the token.
_AUTHORIZE_PARAMS = (
    "response_type", "client_id", "redirect_uri", "state",
    "code_challenge", "code_challenge_method", "resource",
)

# Where the MCP endpoint lives, and therefore the audience every token is minted for.
MCP_PATH = "/mcp"


# RFC 7636 §4.1: 43–128 characters from the unreserved set. Anything else is not a verifier,
# and is refused before it is hashed and compared.
_VERIFIER_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


def _verifier_well_formed(verifier) -> bool:
    return (
        isinstance(verifier, str)
        and 43 <= len(verifier) <= 128
        and all(ch in _VERIFIER_CHARS for ch in verifier)
    )


def _s256(verifier: str) -> str:
    """The PKCE transformation. S256 only — `plain` is not accepted, by anyone, ever."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _redirect_with(redirect_uri: str, status: int = 302, **params) -> RedirectResponse:
    """Back to the client, with the outcome in the query string."""
    clean = {k: v for k, v in params.items() if v is not None}
    joiner = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(f"{redirect_uri}{joiner}{urlencode(clean)}", status_code=status)


def _host_of(url: str) -> str:
    """The host a redirect lands on — what the consent page names as the destination."""
    from urllib.parse import urlparse

    return urlparse(url or "").netloc


def _oauth_error(code: str, description: str, status: int = 400) -> JSONResponse:
    """An error in the shape OAuth defines, which clients parse and show to a person."""
    return JSONResponse(
        status_code=status,
        content={"error": code, "error_description": description},
    )


def _consent_signature(user_id: int, params: dict, issued: int) -> str:
    """HMAC over the account, the issue time and every authorize parameter shown."""
    payload = "|".join(
        ["mcp-consent", str(int(user_id)), str(int(issued))]
        + [str(params.get(name) or "") for name in _AUTHORIZE_PARAMS]
    )
    key = str(require_secret("SECRET_KEY")).encode()
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


def consent_token(user_id: int, params: dict, issued: int = None) -> str:
    """The token the consent page posts back: proof that THIS account was shown THIS request
    on a page this server rendered, recently."""
    issued = int(time.time()) if issued is None else int(issued)
    return f"{issued}.{_consent_signature(user_id, params, issued)}"


def consent_token_valid(token: str, user_id: int, params: dict) -> bool:
    issued, _, signature = (token or "").partition(".")
    try:
        issued = int(issued)
    except ValueError:
        return False
    if not (0 <= time.time() - issued <= CONSENT_TTL):
        return False
    return hmac.compare_digest(signature, _consent_signature(user_id, params, issued))


def _resource_matches(asked, authorised) -> bool:
    """Whether a token request's `resource` names the audience already authorised.

    Absent is accepted: RFC 8707 makes it optional at the token endpoint, and the audience is
    fixed by the authorization either way. Compared without a trailing slash and with the
    scheme and host case-folded, as the specification asks servers to tolerate.
    """
    if not asked:
        return True
    if not authorised:
        return False
    from urllib.parse import urlsplit

    def canonical(uri):
        parts = urlsplit(uri.strip())
        return (parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), parts.query)

    return canonical(asked) == canonical(authorised)


async def _base_url(request: Request) -> str:
    """This install's public URL. Falls back to the request's own origin.

    The fallback matters here more than elsewhere: every URL below is compared byte-for-byte
    by the client (the issuer must match, the resource must match), so answering with a
    different host than the one being talked to breaks the flow with no useful error.
    """
    from fullfinity.engine.middleware import get_base_url

    configured = await get_base_url()
    if configured:
        return configured
    return str(request.base_url).rstrip("/")


class McpOAuthController(Controller):
    _name = "mcp_oauth"

    # --- discovery ---------------------------------------------------------------------

    @route("/.well-known/oauth-protected-resource", methods=["GET"], auth="public")
    async def protected_resource_metadata(self, request: Request):
        """Which authorization server guards this MCP server (RFC 9728).

        Required of the MCP server by the specification, and the first document a client
        reads after its unauthenticated call is refused.
        """
        base = await _base_url(request)
        return JSONResponse({
            "resource": f"{base}{MCP_PATH}",
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
            "scopes_supported": ["mcp"],
            "resource_documentation": f"{base}/api-docs",
        })

    @route("/.well-known/oauth-protected-resource/mcp", methods=["GET"], auth="public")
    async def protected_resource_metadata_for_path(self, request: Request):
        """The same document at the path-specific address RFC 9728 §3.1 builds for `/mcp`.

        A client that never saw the `WWW-Authenticate` header (it read the server URL from a
        config file and went straight to discovery) tries this address first.
        """
        return await self.protected_resource_metadata(request)

    @route("/.well-known/oauth-authorization-server", methods=["GET"], auth="public")
    async def authorization_server_metadata(self, request: Request):
        """What this authorization server supports (RFC 8414).

        `registration_endpoint` is absent on purpose — its absence is how a client learns to
        ask the person for a client id instead of trying to register itself.
        """
        base = await _base_url(request)
        return JSONResponse({
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/mcp/authorize",
            "token_endpoint": f"{base}/oauth/mcp/token",
            "revocation_endpoint": f"{base}/oauth/mcp/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            # Every redirect back to the client names this issuer (RFC 9207), so a client
            # talking to several authorization servers cannot be handed a code from the wrong
            # one. Declared, because a client that sees it declared rejects a response
            # without it.
            "authorization_response_iss_parameter_supported": True,
            "token_endpoint_auth_methods_supported": [
                "client_secret_post", "client_secret_basic", "none",
            ],
            "scopes_supported": ["mcp"],
        })

    # --- authorize ---------------------------------------------------------------------

    async def _check_authorize(self, request: Request, params):
        """Validate an authorization request. Returns `(response, None)` when it must stop
        here, else `(None, context)`.

        Two classes of failure, handled differently on purpose. Anything wrong with the CLIENT
        or its redirect target is answered here, plainly — redirecting an error to an
        unverified address is how an open redirect becomes a phishing page. Once the redirect
        target is known-good, protocol errors go back to it as `?error=`, which is where the
        client is waiting for them.
        """
        client_id = params.get("client_id")
        redirect_uri = params.get("redirect_uri")
        state = params.get("state")
        challenge = params.get("code_challenge")
        method = params.get("code_challenge_method")
        resource = params.get("resource")

        base = await _base_url(request)

        McpClient = get_model("McpClient")
        with elevate():
            client = await McpClient.filter(client_id=client_id, active=True).first()

        if not client:
            return _oauth_error("invalid_client", "No such client is registered here."), None
        if not redirect_uri or not client.allows_redirect(redirect_uri):
            return _oauth_error(
                "invalid_request",
                "That redirect address is not registered for this client.",
            ), None

        # From here the target is trusted, and every answer sent to it names this issuer.
        if params.get("response_type") != "code":
            return _redirect_with(
                redirect_uri, error="unsupported_response_type", state=state, iss=base,
            ), None
        # PKCE is required of every client, not only public ones. OAuth 2.1 folds it into the
        # base flow, and a confidential client gains nothing by skipping it.
        if not challenge or method != "S256":
            return _redirect_with(
                redirect_uri, error="invalid_request", state=state, iss=base,
                error_description="PKCE with S256 is required.",
            ), None

        canonical = f"{base}{MCP_PATH}"
        # The client MUST send `resource`, and it must name this server. Accepting a token
        # request for somewhere else is how a token minted here ends up replayed there.
        if resource and resource.rstrip("/") not in (canonical, base):
            return _redirect_with(
                redirect_uri, error="invalid_target", state=state, iss=base,
                error_description="That resource is not served here.",
            ), None

        return None, {
            "client": client,
            "redirect_uri": redirect_uri,
            "state": state,
            "challenge": challenge,
            "canonical": canonical,
            "issuer": base,
            "params": {name: params.get(name) for name in _AUTHORIZE_PARAMS},
        }

    async def _signed_in(self, request: Request):
        """`(user, user_id)` for the live session, or `(None, None)`."""
        from fullfinity.engine.middleware import _authenticate_user

        user, user_id, _ = await _authenticate_user(request, required=False)
        return user, user_id

    def _group_identifiers(self, user_id: int):
        from fullfinity.engine.middleware import _get_user_group_identifiers

        return _get_user_group_identifiers(user_id)

    async def _refusal(self, user_id, ctx):
        """The redirect that refuses this account, or None when it may go on to consent."""
        if not await is_enabled():
            return _redirect_with(
                ctx["redirect_uri"], error="access_denied", state=ctx["state"],
                iss=ctx["issuer"],
                error_description=t(
                    "This workspace is not open to assistants. An administrator can switch "
                    "it on under Integrations."
                ),
            )
        if not may_connect(self._group_identifiers(user_id)):
            return _redirect_with(
                ctx["redirect_uri"], error="access_denied", state=ctx["state"],
                iss=ctx["issuer"],
                error_description=t("Only staff accounts can connect an assistant to this workspace."),
            )
        return None

    @route("/oauth/mcp/authorize", methods=["GET"], auth="public")
    async def authorize(self, request: Request):
        """Show the person what is being asked, as themselves. Mints nothing."""
        stop, ctx = await self._check_authorize(request, request.query_params)
        if stop is not None:
            return stop

        # Who is asking? A live session, or send them to sign in and come back.
        user, user_id = await self._signed_in(request)
        if not user:
            from fullfinity.engine.middleware import login_redirect_url

            return RedirectResponse(login_redirect_url(request, "/login"), status_code=302)

        refused = await self._refusal(user_id, ctx)
        if refused is not None:
            return refused

        return await self._render_consent(request, user, ctx, consent_token(user_id, ctx["params"]))

    @route("/oauth/mcp/authorize", methods=["POST"], auth="public")
    async def authorize_decision(self, request: Request):
        """The consent page's answer. The only place an authorization code is minted."""
        form = await request.form()
        stop, ctx = await self._check_authorize(request, form)
        if stop is not None:
            return stop

        user, user_id = await self._signed_in(request)
        if not user:
            # A session that ended while the page was open: back through sign-in to the page.
            again = f"/oauth/mcp/authorize?{urlencode({k: v for k, v in ctx['params'].items() if v})}"
            return RedirectResponse(f"/login?next={quote(again)}", status_code=303)

        refused = await self._refusal(user_id, ctx)
        if refused is not None:
            return refused

        # Not from a page this server rendered for this account and this request: refuse
        # without telling the client anything — it is not the party asking.
        if not consent_token_valid(form.get("consent_token"), user_id, ctx["params"]):
            return _oauth_error(
                "access_denied",
                "This authorization request has expired or did not come from this server. "
                "Start connecting again from the assistant.",
                status=403,
            )

        if form.get("decision") != "allow":
            return _redirect_with(
                ctx["redirect_uri"], error="access_denied", state=ctx["state"],
                iss=ctx["issuer"], error_description="The person declined.",
            )

        code = secrets.token_urlsafe(32)
        with elevate():
            await get_model("McpAuthCode").create(
                code_hash=hash_secret(code),
                client=ctx["client"].id,
                user=user_id,
                redirect_uri=ctx["redirect_uri"],
                code_challenge=ctx["challenge"],
                resource=ctx["canonical"],
                expires_at=datetime.utcnow() + CODE_TTL,
            )
        # 303: the browser follows a POST's redirect with a GET, which is what the client's
        # callback expects.
        return _redirect_with(
            ctx["redirect_uri"], code=code, state=ctx["state"], iss=ctx["issuer"], status=303,
        )

    async def _render_consent(self, request: Request, user, ctx, token: str):
        """The consent page, on the server-rendered public shell (core's `web` controller).

        Framing is forbidden: a consent button inside someone else's page is how a person is
        tricked into clicking Allow without seeing what they allow.
        """
        from fullfinity.engine.web_page import _get_web_controller

        web = await _get_web_controller(request)
        path = "oauth/mcp/authorize"
        web._current_request = request
        web._preview_mode = False
        web._draft_settings = None
        web._preview_theme_module_id = None
        db_result = await web._handle_database_selection(request, path)
        if db_result is not None:
            return db_result
        title = t("Connect an assistant")
        page = web._create_dynamic_page(title)
        request_context = await web._get_request_context(request, path)
        render_context = await web._build_render_context(page, [], request_context)

        company = None
        with elevate():
            company_model = get_model("Company")
            if env_ctx.get().company_id:
                company = await company_model.filter(id=env_ctx.get().company_id).first()

        content = _consent_env.get_template("mcp_consent.jinja").render(
            **render_context,
            client_name=ctx["client"].name,
            account_name=user.display_name or user.name,
            account_email=user.email or "",
            workspace=(company.name if company else ""),
            params=ctx["params"],
            consent_token=token,
            redirect_host=_host_of(ctx["redirect_uri"]),
        )
        html = await web._render_page(page, [content], render_context)
        response = await web._build_response(request, html, request_context)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        return response

    # --- token -------------------------------------------------------------------------

    @route("/oauth/mcp/token", methods=["POST"], auth="public")
    async def token(self, request: Request):
        """Code for tokens, or refresh for fresher ones."""
        form = await request.form()
        grant = form.get("grant_type")
        if grant == "authorization_code":
            return await self._exchange_code(request, form)
        if grant == "refresh_token":
            return await self._refresh(request, form)
        return _oauth_error("unsupported_grant_type", "Only authorization_code and refresh_token.")

    async def _client_of(self, form, request):
        """The authenticated client, or None. Accepts POST body or HTTP Basic."""
        client_id = form.get("client_id")
        client_secret = form.get("client_secret")

        if not client_id:
            header = request.headers.get("Authorization") or ""
            if header.lower().startswith("basic "):
                try:
                    decoded = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8")
                    client_id, _, client_secret = decoded.partition(":")
                except Exception:
                    return None

        with elevate():
            client = await get_model("McpClient").filter(
                client_id=client_id, active=True,
            ).first()
        if not client or not await client.authenticate(client_secret):
            return None
        return client

    async def _exchange_code(self, request, form):
        client = await self._client_of(form, request)
        if not client:
            return _oauth_error("invalid_client", "Client authentication failed.", status=401)

        code = form.get("code")
        verifier = form.get("code_verifier")
        redirect_uri = form.get("redirect_uri")

        McpAuthCode = get_model("McpAuthCode")
        with elevate():
            # Locked, so two exchanges of the same code racing each other are serialised: the
            # second reads it already consumed. Without the lock both read "unused" before
            # either wrote, and one stolen code minted two token pairs.
            entry = await McpAuthCode.filter(
                code_hash=hash_secret(code or "")
            ).select_for_update().first()
            if not entry or entry.consumed:
                return _oauth_error("invalid_grant", "That code is not usable.")
            if entry.expires_at and entry.expires_at < datetime.utcnow():
                return _oauth_error("invalid_grant", "That code has expired.")
            if entry.client_id != client.id or entry.redirect_uri != redirect_uri:
                return _oauth_error("invalid_grant", "That code was issued for something else.")
            if not _verifier_well_formed(verifier) or not hmac.compare_digest(
                _s256(verifier), entry.code_challenge or "",
            ):
                return _oauth_error("invalid_grant", "PKCE verification failed.")
            # RFC 8707: a token request may name its resource, and the MCP specification has
            # clients always send it. It must be the one this code was authorised for — the
            # token is minted for that audience whatever is asked here, so a mismatch is a
            # client confused about where the token will be used, and is told so.
            if not _resource_matches(form.get("resource"), entry.resource):
                return _oauth_error("invalid_target", "That resource is not the one authorised.")

            # Spent before the tokens exist, so a replay of the same code loses the race
            # rather than minting a second pair.
            await entry.update(consumed=True)
            record, access, refresh = await get_model("McpAccessToken").mint(
                entry.client_id, entry.user_id, entry.resource,
            )

        return self._token_response(access, refresh)

    async def _refresh(self, request, form):
        client = await self._client_of(form, request)
        if not client:
            return _oauth_error("invalid_client", "Client authentication failed.", status=401)

        presented = form.get("refresh_token") or ""
        with elevate():
            token = await get_model("McpAccessToken").filter(
                refresh_hash=hash_secret(presented),
            ).include_archived().first()
            if not token or not token.active or token.client_id != client.id:
                return _oauth_error("invalid_grant", "That refresh token is not usable.")
            if token.refresh_expires_at and token.refresh_expires_at < datetime.utcnow():
                return _oauth_error("invalid_grant", "That refresh token has expired.")
            # The account must still stand behind the grant: a refresh issued before a password
            # change (or for an account since deactivated) must not rotate into a fresh pair —
            # rotation restarts the refresh window, so that would keep it alive indefinitely.
            owner = await get_model("User").filter(id=token.user_id).include_archived().first()
            if token.owner_refuses(owner):
                return _oauth_error("invalid_grant", "That refresh token is not usable.")
            if not _resource_matches(form.get("resource"), token.resource):
                return _oauth_error("invalid_target", "That resource is not the one authorised.")
            access, refresh = await token.rotate()

        return self._token_response(access, refresh)

    def _token_response(self, access, refresh):
        from ..models.oauth import ACCESS_TTL

        return JSONResponse(
            content={
                "access_token": access,
                "token_type": "Bearer",
                "expires_in": int(ACCESS_TTL.total_seconds()),
                "refresh_token": refresh,
                "scope": "mcp",
            },
            # A token response must never be cached, by anything, anywhere.
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    # --- revoke ------------------------------------------------------------------------

    @route("/oauth/mcp/revoke", methods=["POST"], auth="public")
    async def revoke(self, request: Request):
        """Give a token back (RFC 7009).

        Always answers 200, even for a token that does not exist — the endpoint must not become
        a way to ask whether a given string is a live credential.
        """
        form = await request.form()
        client = await self._client_of(form, request)
        presented = form.get("token") or ""

        if client:
            digest = hash_secret(presented)
            with elevate():
                token = await get_model("McpAccessToken").filter(
                    Q(token_hash=digest) | Q(refresh_hash=digest),
                ).include_archived().first()
                if token and token.client_id == client.id:
                    await token.update(active=False)
        return JSONResponse({}, status_code=200)
