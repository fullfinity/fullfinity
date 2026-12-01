# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# outbound: reads the identity provider's public discovery document.
from fullfinity.engine.base import *

# Preset endpoint sets for the well-known providers, so an admin only pastes a client id/secret.
# Each maps preset name → the OIDC/OAuth2 endpoints. `Custom` uses the record's own issuer/urls.
_PRESETS = {
    "Google": {
        "type": "OIDC",
        "issuer": "https://accounts.google.com",
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "jwks_url": "https://www.googleapis.com/oauth2/v3/certs",
        "scopes": "openid email profile",
    },
    "Microsoft": {
        "type": "OIDC",
        "issuer": "https://login.microsoftonline.com/common/v2.0",
        "authorize_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token_url": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "jwks_url": "https://login.microsoftonline.com/common/discovery/v2.0/keys",
        "scopes": "openid email profile",
    },
    "GitHub": {
        # GitHub is OAuth2 (no id_token) → we read identity from its userinfo API.
        "type": "OAuth2",
        "authorize_url": "https://github.com/login/oauth/authorize",
        "token_url": "https://github.com/login/oauth/access_token",
        "userinfo_url": "https://api.github.com/user",
        "scopes": "read:user user:email",
    },
}


class IdentityProvider(Model):
    """An external identity provider a deployment offers as a login option ("Continue with …").

    Records, not config: an admin adds Google / Microsoft / GitHub / any OIDC IdP / Fullfinity ID in
    Settings → Authentication, and each enabled one becomes a button on the login page. This is the
    reusable SSO capability every deployment gets — the managed platform's "Login with Fullfinity" is
    just one seeded record of this kind (see the `sso` scope doc)."""

    _verbose_name = "Identity Provider"
    _name_field = "name"
    _order_by = ["sequence ASC", "id ASC"]

    name = Char(max_length=64, required=True, description="Name",
                hint="Internal name, e.g. 'Google Workspace', 'Corporate Okta'.")
    slug = Char(max_length=32, required=True, unique=True, index=True, description="Slug",
                hint="Stable id used in the login URL (/auth/sso/<slug>/…). Lowercase, no spaces.")
    enabled = Boolean(default=True, description="Enabled",
                      hint="Show this provider as a login option.")
    sequence = Integer(default=10, description="Sequence", hint="Button order on the login page.")
    button_label = Char(max_length=64, description="Button Label",
                        hint="Login button text, e.g. 'Continue with Google'. Defaults to the name.")
    icon = Char(max_length=32, description="Icon", hint="Optional icon name for the button.")

    preset = Selection(
        choices=["Custom", "Google", "Microsoft", "GitHub", "Fullfinity ID"],
        default="Custom", description="Preset",
        hint="Pre-fills the provider's endpoints. Custom = enter the OIDC issuer / URLs yourself.")
    provider_type = Selection(
        choices=["OIDC", "OAuth2"], default="OIDC", description="Protocol",
        hint="OIDC verifies a signed id_token (JWKS); OAuth2 reads identity from a userinfo endpoint.")

    # OIDC issuer — for a Custom OIDC provider we discover authorize/token/jwks/userinfo from
    # <issuer>/.well-known/openid-configuration when the explicit URLs are blank.
    issuer = Char(max_length=255, description="Issuer URL",
                  hint="For a Custom OIDC provider: its issuer, e.g. https://id.acme.com.")
    authorize_url = Char(max_length=255, description="Authorization URL")
    token_url = Char(max_length=255, description="Token URL")
    jwks_url = Char(max_length=255, description="JWKS URL", hint="OIDC: where the signing keys live.")
    userinfo_url = Char(max_length=255, description="Userinfo URL",
                        hint="OAuth2 / OIDC userinfo endpoint used to read the user's email + name.")

    client_id = Char(max_length=255, description="Client ID")
    client_secret = Encrypted(description="Client Secret",
                              hint="Confidential clients only; leave blank for a PKCE-public client.")
    is_public = Boolean(default=False, description="Public (PKCE)",
                        hint="No client secret — uses PKCE. For SPAs / a shared public client.")
    scopes = Char(max_length=255, description="Scopes", default="openid email profile")

    jit_provision = Boolean(
        default=False, description="Auto-create Users (JIT)",
        hint="Create a local user on first login for a verified identity that has no account yet. "
             "Leave OFF unless you want anyone who can authenticate at this provider to get an account.")
    jit_default_group = ManyToOne(
        "Group", related_name="sso_jit_providers", on_delete="SET NULL",
        description="Default Group for New Users",
        hint="Group a JIT-created user joins. When set, it is authoritative — the user gets exactly "
             "this group, so an external customer never keeps the Default User Template's internal "
             "groups (and its access) on top of it.")
    # Off unless chosen: on, it hands administrator rights to whoever signs in first on a
    # workspace with no administrator, so it must be a decision, never a default nobody saw.
    # The Fullfinity ID provider turns it on itself (`ensure_fullfinity_provider`) — its
    # entry is restricted to the owning organization.
    jit_bootstrap_admin = Boolean(
        default=False, description="First User Becomes Admin",
        hint="When this workspace has no administrator, the first user signing in through this "
             "provider becomes one. Turn on only for a provider just your own people can sign in "
             "at — never one where strangers can authenticate.")
    link_by_verified_email = Boolean(
        default=False, description="Sign In Existing Users by Email",
        hint="Let someone who already has an account here sign in through this provider the first "
             "time, matched by email address — only when the provider confirms it verified that "
             "address. Turn on only for a provider you trust to verify every address (e.g. your own "
             "Google Workspace). Off, an existing account can only be reached through this provider "
             "once it is already linked.")
    allowed_email_domains = Char(
        max_length=255, description="Allowed Email Domains",
        hint="Optional comma-separated allowlist, e.g. 'acme.com,acme.io'. Blank = any domain. "
             "When set, only an address the provider verified is accepted.")
    required_organization = Char(
        max_length=255, description="Members of Organization Only",
        hint="An organization reference at this provider. When set, only people whose "
             "`organizations` claim includes it can sign in — checked on every sign-in, so "
             "leaving the organization ends access here too. A hosted workspace sets it to the "
             "organization that owns it.")
    sync_org_claim = Boolean(
        default=False, description="Sync Organizations",
        hint="Mirror the provider's `organizations` claim into local memberships (Fullfinity ID).")

    active = Boolean(default=True, description="Active")

    def display_label(self) -> str:
        return self.button_label or self.name

    async def apply_identity_claims(self, user, claims):
        """Mirror anything else the provider asserted about ``user`` into local records,
        at the end of a successful sign-in.

        Base SSO authenticates and stops there — it knows nothing beyond identity, so this
        is a no-op. Whatever consumes a claim owns the model behind it and overrides this;
        the organizations claim behind `sync_org_claim` is mirrored by the sso_accounts
        bridge, which is the only module that can see both an identity provider and an
        Organization. Called unconditionally, so an override reads its own settings.
        """
        return None

    def _preset(self) -> dict:
        return _PRESETS.get(self.preset, {})

    async def resolved_endpoints(self) -> dict:
        """The effective {type, authorize_url, token_url, jwks_url, userinfo_url, issuer, scopes},
        merging (in priority): the record's explicit fields → the named preset → OIDC discovery of a
        Custom provider's issuer. Discovery is only hit when a Custom OIDC issuer is set and the
        explicit URLs are blank."""
        p = self._preset()
        issuer = (self.issuer or p.get("issuer") or "").rstrip("/")
        out = {
            "type": self.provider_type or p.get("type") or "OIDC",
            "issuer": issuer,
            "authorize_url": self.authorize_url or p.get("authorize_url"),
            "token_url": self.token_url or p.get("token_url"),
            "jwks_url": self.jwks_url or p.get("jwks_url"),
            "userinfo_url": self.userinfo_url or p.get("userinfo_url"),
            "scopes": self.scopes or p.get("scopes") or "openid email profile",
        }
        # Fullfinity ID: our provider's endpoints derive from its issuer.
        if self.preset == "Fullfinity ID" and issuer:
            out.update(type="OIDC",
                       authorize_url=out["authorize_url"] or f"{issuer}/oauth/authorize",
                       token_url=out["token_url"] or f"{issuer}/oauth/token",
                       jwks_url=out["jwks_url"] or f"{issuer}/.well-known/jwks.json",
                       userinfo_url=out["userinfo_url"] or f"{issuer}/oauth/userinfo")
        # Custom OIDC discovery: fill any blank endpoint from the issuer's discovery document.
        if out["type"] == "OIDC" and issuer and not (out["authorize_url"] and out["token_url"] and out["jwks_url"]):
            disc = await self._discover(issuer)
            for k, dk in (("authorize_url", "authorization_endpoint"), ("token_url", "token_endpoint"),
                          ("jwks_url", "jwks_uri"), ("userinfo_url", "userinfo_endpoint")):
                out[k] = out[k] or disc.get(dk)
        return out

    async def _discover(self, issuer: str) -> dict:
        import httpx
        try:
            async with httpx.AsyncClient(timeout=10.0) as http:
                r = await http.get(f"{issuer}/.well-known/openid-configuration")
                return r.json() if r.status_code < 400 else {}
        except Exception:
            return {}

    async def ensure_fullfinity_provider(cls, issuer, client_id, is_public=True, jit=True,
                                         organization_reference=None):
        """Upsert the managed-platform "Login with Fullfinity" provider (idempotent, by slug). Seeded
        into a hosted tenant/instance DB at onboarding so its owner logs in via Fullfinity ID — the
        RECORD form of what used to be `OIDC_CLIENT_*` env baked into cloud-init. `enabled` follows
        whether an issuer is actually configured, so a control plane without SSO wired just leaves the
        button hidden rather than showing a broken one."""
        vals = dict(
            name="Fullfinity ID", preset="Fullfinity ID", provider_type="OIDC",
            button_label="Continue with Fullfinity ID", icon="KeyRound",
            issuer=(issuer or "").rstrip("/"), client_id=client_id or "",
            is_public=bool(is_public), jit_provision=bool(jit), sync_org_claim=True,
            # The owner of a hosted workspace becomes its administrator by signing in here;
            # only members of the owning organization get through this provider.
            jit_bootstrap_admin=True,
            enabled=bool(issuer and client_id))
        if organization_reference:
            vals["required_organization"] = organization_reference
        with elevate():
            existing = await cls.filter(slug="fullfinity").first()
            if existing:
                await existing.update(**vals)
                return existing
            return (await cls.create(slug="fullfinity", **vals))[0]

    async def required_organization_reference(self) -> str:
        """The organization this provider admits: its own setting, else — for the managed
        Fullfinity ID login on a hosted workspace — the workspace's owning organization, which
        the platform records in the workspace at onboarding."""
        if self.required_organization:
            return self.required_organization
        if self.preset == "Fullfinity ID":
            from fullfinity.engine.workspace import get_workspace_organization

            return await get_workspace_organization()
        return ""

    async def admits_organizations(self, claims) -> bool:
        """Whether the identity's `organizations` claim includes the required organization
        (always, when none is required)."""
        required = await self.required_organization_reference()
        if not required:
            return True
        orgs = (claims or {}).get("organizations") or []
        return any(isinstance(o, dict) and str(o.get("reference") or "") == required for o in orgs)

    def email_allowed(self, email: str) -> bool:
        """Whether `email` passes the optional domain allowlist (blank allowlist = allow all)."""
        allow = [d.strip().lower() for d in (self.allowed_email_domains or "").split(",") if d.strip()]
        if not allow:
            return True
        dom = (email or "").rsplit("@", 1)[-1].lower()
        return dom in allow
