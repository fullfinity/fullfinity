# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""OAuth 2.1 for MCP — the part that makes a connection belong to a PERSON.

An API key authenticates a service account. That is right for a script and wrong for an
assistant someone talks to: everything this module does underneath — record rules narrowing a
search, `whoami` naming a company, `describe_model` reporting what you may write — is answered
about the account making the call. Hand ten people one key and all ten become one account, and
the permission model collapses into a single shared identity. So each person authorises as
themselves and gets a token of their own.

**Opaque tokens, not JWTs.** Here the authorisation server and the resource server are the same
install, so a token can simply be looked up — which buys immediate revocation (a signed token
stays valid until it expires, whatever an administrator does) and keeps the audience check a
column comparison rather than a signature claim. The identity provider in `custom/fullfinity_id`
signs RS256 for the opposite reason: its relying parties are other services that must verify
without calling back. Different problem, different answer.

**Hashed at rest**, like `UserApiKey` and for the same reason: a database dump must not be a
box of working credentials.
"""
import hashlib
import secrets
from datetime import datetime, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.Q import Q

# Every token this module issues carries its scheme in the first characters, so the
# authenticator can tell one credential from another without a database lookup per kind.
ACCESS_PREFIX = "mcp_"
REFRESH_PREFIX = "mcpr_"

# Short, because a leaked access token is only useful while it lives and a refresh token is
# right there to replace it. The refresh window is what decides how long someone stays
# connected without being asked to sign in again.
ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)
CODE_TTL = timedelta(minutes=5)


def hash_secret(raw: str) -> str:
    """SHA-256, not bcrypt — the same reasoning as `UserApiKey.hash_key`: these are 32 bytes
    from `secrets`, so brute force is not the threat and a per-request bcrypt would be."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _loopback_without_port(uri: str):
    """`(scheme, host, path, query)` for an http loopback URI, or None for anything else.

    `localhost` is included although RFC 8252 prefers the literal address: clients do send
    it, and it names this same machine, so refusing it only breaks them. All three spellings
    match each other.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(uri)
        parts.port  # a malformed port raises here, and such an address matches nothing
    except ValueError:
        return None
    if parts.scheme != "http" or parts.hostname not in _LOOPBACK_HOSTS or parts.fragment:
        return None
    # The three names are one machine, and clients move between them — Claude Code sent
    # 127.0.0.1 for one release and localhost for the next — so the host is "loopback",
    # not whichever spelling was registered.
    return parts.scheme, "loopback", parts.path or "/", parts.query


class McpClient(Model):
    """An application allowed to ask people for access to this workspace.

    Registered by an administrator rather than by the client itself. Dynamic Client
    Registration is a SHOULD in the MCP specification, not a MUST, and the assistants that
    matter offer a place to paste a client id and secret — so a register an administrator
    controls is both sufficient and a smaller thing to secure than an endpoint that mints
    clients for anyone who asks.
    """

    _verbose_name = "MCP Client"

    name = Char(
        max_length=255, required=True, index=True, description="Name",
        hint="What this is — \"Claude Desktop\", \"the team's assistant\".",
    )
    client_id = Char(
        max_length=64, required=True, index=True, unique=True, readonly=True,
        clone=False, description="Client ID",
        hint="Paste this into the assistant's connector settings.",
    )
    client_secret_hash = Char(
        max_length=64, write_only=True, clone=False, description="Secret Hash",
    )
    secret_hint = Char(
        max_length=32, readonly=True, clone=False, description="Secret",
        hint="The visible fragment. The full value is shown once, when the client is created.",
    )
    is_public = Boolean(
        default=False, description="Public Client",
        hint="A client that cannot keep a secret — a desktop app or a single-page app. It "
             "proves itself with PKCE instead.",
    )
    redirect_uris = Text(
        required=True, description="Redirect URIs",
        hint="One per line. Matched exactly — never by prefix — so a stolen authorization "
             "code cannot be sent anywhere else. A desktop app's address on this machine "
             "(http://127.0.0.1/…) matches on any port, since it is handed a new one at "
             "every sign-in.",
    )
    active = Boolean(
        default=True, description="Active",
        hint="Archiving a client refuses new authorizations and every token it holds.",
    )

    def allows_redirect(self, candidate: str) -> bool:
        """Exact match against the registered list — except a loopback address's PORT.

        Exact, never a prefix or a wildcard: prefix matching is how an attacker's
        `https://good.example.com.evil.test/` gets accepted by a check for
        `https://good.example.com/`.

        The one relaxation is the one OAuth 2.1 requires (RFC 8252 §7.3): a native app
        receives the callback on a port the operating system hands it at sign-in, a
        different one each time, so a loopback redirect matches on everything BUT the port.
        Registering `http://127.0.0.1/callback` admits `http://127.0.0.1:53127/callback`.
        Matched exactly, a desktop client could never complete sign-in at all. Scheme,
        host, path and query must still be identical, and only for loopback hosts — a
        port on any other host is part of the address.
        """
        registered = [u.strip() for u in (self.redirect_uris or "").splitlines() if u.strip()]
        if candidate in registered:
            return True
        loopback = _loopback_without_port(candidate)
        return loopback is not None and any(
            _loopback_without_port(uri) == loopback for uri in registered
        )

    async def issue(cls, name, redirect_uris, is_public=False):
        """Create a client and return (record, plaintext_secret_or_None)."""
        client_id = "mcpc_" + secrets.token_urlsafe(16)
        raw_secret = None if is_public else secrets.token_urlsafe(32)
        record = await cls.create(
            name=name,
            client_id=client_id,
            redirect_uris=redirect_uris,
            is_public=is_public,
            client_secret_hash=hash_secret(raw_secret) if raw_secret else None,
            secret_hint=f"{raw_secret[:6]}…{raw_secret[-4:]}" if raw_secret else None,
        )
        return record[0], raw_secret

    async def action_new_client(cls):
        """Open the registration wizard. Declared `(cls)` — about the model, not a record —
        so the toolbar offers it with nothing selected."""
        return {
            "type": "wizard",
            "model": "McpClientNewWizard",
            "title": t("Register MCP Client"),
        }

    async def action_revoke(self):
        """Archive a client, refusing new authorizations and every token it holds."""
        for record in self:
            await record.update(active=False)
        return {
            "type": "notify",
            "title": t("Client revoked"),
            "message": t("Connections through this client are refused from now on."),
            "color": "green",
        }

    async def authenticate(self, presented_secret: str) -> bool:
        """Whether a presented secret matches. A public client has none and needs none."""
        if self.is_public:
            return True
        if not presented_secret or not self.client_secret_hash:
            return False
        return secrets.compare_digest(self.client_secret_hash, hash_secret(presented_secret))


class McpAuthCode(Model):
    """A single-use authorization code, exchanged once for tokens.

    Carries the PKCE challenge and the `resource` the client asked for, so the token minted
    from it is bound to the server the user actually authorised — not to whatever the client
    names later.
    """

    _verbose_name = "MCP Authorization Code"
    _name_field = "client"

    code_hash = Char(max_length=64, required=True, index=True, unique=True, write_only=True,
                     clone=False, description="Code Hash")
    client = ManyToOne("McpClient", related_name="auth_codes", on_delete="CASCADE",
                       required=True, description="Client")
    user = ManyToOne("User", related_name="mcp_auth_codes", on_delete="CASCADE",
                     required=True, description="User")
    redirect_uri = Char(max_length=512, required=True, description="Redirect URI")
    code_challenge = Char(max_length=255, required=True, description="PKCE Challenge")
    resource = Char(max_length=512, description="Resource",
                    hint="The MCP server this authorization was for.")
    expires_at = Datetime(required=True, description="Expires At")
    consumed = Boolean(default=False, description="Consumed")

    async def cron_purge(cls):
        """Drop spent and expired codes. They are single-use and live minutes."""
        cutoff = datetime.utcnow() - timedelta(hours=1)
        with elevate():
            stale = await cls.filter(Q(consumed=True) | Q(expires_at__lt=cutoff)).all()
            if stale:
                await cls.delete(stale)


class McpAccessToken(Model):
    """What an assistant presents on every request, and who it speaks for.

    The audience is a stored column (`resource`), checked on every call. A token minted for one
    install must not work on another, and a token minted for this MCP endpoint must not
    authenticate anything else — which is the whole point of the specification requiring the
    server to verify it was the intended recipient.
    """

    _verbose_name = "MCP Access Token"
    _name_field = "client"

    token_hash = Char(max_length=64, required=True, index=True, unique=True, write_only=True,
                      clone=False, description="Token Hash")
    refresh_hash = Char(max_length=64, index=True, write_only=True, clone=False,
                        description="Refresh Hash")
    client = ManyToOne("McpClient", related_name="tokens", on_delete="CASCADE", required=True,
                       description="Client")
    user = ManyToOne("User", related_name="mcp_tokens", on_delete="CASCADE", required=True,
                     description="Account")
    resource = Char(max_length=512, description="Resource")
    expires_at = Datetime(required=True, description="Expires At")
    refresh_expires_at = Datetime(description="Refresh Expires At")
    # When the CURRENT pair was issued (minted or rotated). Compared with the owner's
    # `sessions_revoked_at`: a password change or deactivation ends every session the person
    # holds, and an assistant's grant is one — so a pair issued before it is refused, and since
    # a refresh is refused too, it can never be rotated past the revocation.
    issued_at = Datetime(readonly=True, clone=False, description="Issued At")
    last_used = Datetime(readonly=True, clone=False, description="Last Used")
    active = Boolean(default=True, description="Active",
                     hint="Archiving revokes it immediately — the token is looked up on every "
                          "call, so there is no window where a revoked one still works.")

    async def mint(cls, client_id, user_id, resource):
        """Issue an access + refresh pair. Returns (record, access_plain, refresh_plain)."""
        access = ACCESS_PREFIX + secrets.token_urlsafe(32)
        refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
        now = datetime.utcnow()
        record = await cls.create(
            token_hash=hash_secret(access),
            refresh_hash=hash_secret(refresh),
            client=client_id,
            user=user_id,
            resource=resource,
            expires_at=now + ACCESS_TTL,
            refresh_expires_at=now + REFRESH_TTL,
            issued_at=now,
        )
        return record[0], access, refresh

    async def rotate(self, resource=None):
        """Replace both halves. Called on every refresh.

        Rotation is required for public clients and applied to all of them: a refresh token
        that never changes is a long-lived credential sitting in a config file, and a stolen
        one is indistinguishable from the real client until it expires. Rotating means the
        theft shows up — the victim's next refresh fails.
        """
        access = ACCESS_PREFIX + secrets.token_urlsafe(32)
        refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
        now = datetime.utcnow()
        await self.update(
            token_hash=hash_secret(access),
            refresh_hash=hash_secret(refresh),
            expires_at=now + ACCESS_TTL,
            refresh_expires_at=now + REFRESH_TTL,
            issued_at=now,
            resource=resource or self.resource,
        )
        return access, refresh

    def owner_refuses(self, owner) -> bool:
        """Whether the account this pair speaks for no longer stands behind it: missing,
        deactivated, or signed out everywhere (a password change) since the pair was issued.

        One answer for both doors — the access token on every call and the refresh token at the
        token endpoint — so neither can keep a grant alive that the other has ended. A pair with
        no recorded issue time predates the column and is treated as issued before any
        revocation.
        """
        if owner is None or not owner.active:
            return True
        revoked = owner.sessions_revoked_at
        if revoked is None:
            return False
        return self.issued_at is None or self.issued_at < revoked

    async def resolve(cls, presented: str, request_path: str = None):
        """The user id a presented access token authenticates as, or None.

        Runs before any user context exists, so it answers elevated from its own table. Every
        refusal returns None — a caller must not learn which of "no such token", "revoked",
        "expired" or "wrong audience" applies.

        The audience check is the load-bearing one and it is why `request_path` is taken: a
        token issued for this workspace's MCP endpoint must not be usable as a general session
        credential on the rest of the API.
        """
        if not presented or not presented.startswith(ACCESS_PREFIX):
            return None

        with elevate():
            token = await cls.filter(
                token_hash=hash_secret(presented)
            ).include_archived().first()
            if not token or not token.active:
                return None
            if token.expires_at and token.expires_at < datetime.utcnow():
                return None

            client = await get_model("McpClient").filter(
                id=token.client_id
            ).include_archived().first()
            if not client or not client.active:
                return None

            # Audience. The stored resource is a URL whose path is the MCP endpoint; a request
            # to anything else is refused rather than quietly honoured. EXACTLY that path: a
            # prefix test let `/mcp` authorise `/mcpanything`, and a token with no recorded
            # audience is not a token for everywhere — it is refused everywhere.
            if request_path is not None:
                if not token.resource:
                    return None
                from urllib.parse import urlparse

                allowed = (urlparse(token.resource).path or "/mcp").rstrip("/") or "/mcp"
                if request_path.rstrip("/") != allowed:
                    return None

            owner = await get_model("User").filter(
                id=token.user_id
            ).include_archived().first()
            if token.owner_refuses(owner):
                return None

            now = datetime.utcnow()
            if not token.last_used or (now - token.last_used) > timedelta(minutes=5):
                await token.update(last_used=now)
            # Which assistant this is, for the activity log — the person alone does not say,
            # and "which connection did that" is what an administrator revoking one needs.
            # Stamped here, where the token is in hand, as an API key stamps its own id.
            from fullfinity.engine.middleware import set_request_ctx

            set_request_ctx("mcp_client_id", token.client_id)
            return token.user_id

    async def cron_purge(cls):
        """Drop tokens whose refresh window has closed — they can never be revived."""
        with elevate():
            stale = await cls.filter(
                Q(refresh_expires_at__lt=datetime.utcnow())
            ).include_archived().all()
            if stale:
                await cls.delete(stale)


class McpClientNewWizard(Model):
    """Register an assistant, and show its credentials once.

    A wizard rather than a plain form because the secret is stored hashed: the moment it is
    created is the only moment it can be read, and a form that saved and returned to a list
    would leave the administrator with a client they cannot finish configuring.
    """

    _verbose_name = "Register MCP Client"
    _transient = True

    name = Char(
        max_length=255, required=True, description="Name",
        hint="What is connecting — \"Claude Desktop\", \"the sales team's assistant\".",
    )
    is_public = Boolean(
        default=True, description="Cannot Keep a Secret",
        hint="True for a desktop or mobile app, which anyone can unpack — it proves itself "
             "with PKCE instead of a secret. False only for a server you control.",
    )
    redirect_uris = Text(
        required=True, description="Redirect URIs",
        hint="One per line, copied exactly from the assistant's own documentation. Matched "
             "exactly, so a trailing slash matters — except the port of an address on this "
             "machine (http://127.0.0.1/…), which a desktop app picks at every sign-in.",
    )

    async def action_create(self):
        for record in self:
            client, secret = await get_model("McpClient").issue(
                name=record.name,
                redirect_uris=record.redirect_uris,
                is_public=record.is_public,
            )
            return {
                "type": "wizard",
                "model": "McpClientSecretWizard",
                "title": t("Copy these details"),
                "ctx": {
                    "default_name": client.name,
                    "default_client_id": client.client_id,
                    # A public client has no secret; the field simply stays empty, which is
                    # the honest thing to show rather than inventing one nothing will check.
                    "default_client_secret": secret or "",
                },
            }


class McpClientSecretWizard(Model):
    """Shows a freshly registered client's credentials, once."""

    _verbose_name = "Copy These Details"
    _transient = True

    name = Char(max_length=255, readonly=True, description="Name")
    client_id = Char(max_length=64, readonly=True, description="Client ID")
    client_secret = Char(max_length=128, readonly=True, description="Client Secret")

    async def action_done(self):
        return {"type": "close", "reload": True}
