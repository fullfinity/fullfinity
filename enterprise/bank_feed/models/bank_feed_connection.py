# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A connected bank login — one authorization of one institution for one company.

`BankFeedConnection` is a real per-company record (unlike the shared `Integration`): it
holds the provider handle for a single bank link (requisition / item / connection id),
its access tokens, and the consent lifecycle. Its `accounts` are the individual bank
accounts discovered under the link, each mapped to a `Journal`.

The connect flow is a hosted redirect: `action_connect` asks the provider for a hosted
bank-auth URL and returns it as a `url` client action; the provider redirects the user
back to the module's callback route, which calls `finalize_bank_link` to exchange the
grant and create the `BankFeedAccount` rows.
"""

import secrets
from urllib.parse import urlencode
from datetime import datetime, timezone

from fullfinity.engine.base import *


class BankFeedConnection(Model):
    _verbose_name = "Bank Connection"
    # `status` is the consent lifecycle the provider drives (Connecting, Connected, Reauth
    # Required, Expired, Error) — no state is final: each one is left by a token refresh, a
    # sync or a reconnect, all of which rewrite this record. Nothing locks.
    _controlled_edits = []
    _order_by = ["id DESC"]
    _track = True
    _collaborate = True

    name = Char(
        max_length=150,
        description="Name",
        hint="Shown in the bank-feeds list — usually the bank's name.",
    )
    company = ManyToOne(
        "Company",
        related_name="bank_feed_connections",
        required=True,
        on_delete="CASCADE",
        description="Company",
        default=lambda self: get_user_company(self),
    )
    integration = ManyToOne(
        "Integration",
        related_name="bank_feed_connections",
        required=True,
        on_delete="RESTRICT",
        description="Provider",
        hint="The bank-feed provider to connect through.",
        filter="Q(enabled=True) & Q(provides__code='bank_feed')",
    )
    requires_institution = Boolean(
        description="Requires Bank Selection",
        calculate="calculate_requires_institution",
        store=True,
        hint="Some providers need the bank chosen before connecting; others let you "
        "pick it on their own page.",
    )
    country = Char(
        max_length=2,
        description="Country",
        hint="ISO country code (e.g. GB, DE) — used to list banks for providers that "
        "need one chosen up front.",
    )
    institution = ManyToOne(
        "BankFeedInstitution",
        related_name="connections",
        on_delete="SET NULL",
        description="Bank",
        filter="Q(integration=integration) & Q(country=country)",
    )

    # Provider handles / consent lifecycle.
    # The single-use nonce of the connect attempt in progress: minted by `action_connect`,
    # echoed back by the provider's redirect, and cleared by the callback the moment it is
    # accepted. The callback finalizes nothing without it (see routes/callback.py).
    reference = Char(max_length=64, description="Reference", hint="Correlation token for the connect flow.")
    external_id = Char(max_length=255, description="Provider Connection Id")
    # Provider-specific transient handles the connect flow needs to carry across the
    # redirect (Plaid link token, GoCardless requisition/agreement id, …). Provider code
    # owns the shape; the backbone never inspects it.
    provider_data = JSON(description="Provider Data")
    access_token = Encrypted(description="Access Token")
    refresh_token = Encrypted(description="Refresh Token")
    token_expires_at = Datetime(description="Token Expires At")
    consent_expires_at = Datetime(description="Consent Expires At")

    status = Selection(
        choices=["New", "Connecting", "Connected", "Reauth Required", "Expired", "Error"],
        default="New",
        max_length=30,
        description="Status",
    )
    error_message = Text(description="Last Error")
    last_synced = Datetime(description="Last Synced On")

    accounts = OneToMany(
        related_model="BankFeedAccount",
        related_name="connection",
    )

    @Model.calculate("integration")
    async def calculate_requires_institution(self):
        for record in self:
            requires = False
            if record.integration:
                requires = await record.integration.bank_feed_requires_institution()
            record.requires_institution = requires

    async def _redirect_uri(self, *, carry_state: bool = False) -> str:
        """The provider redirects the user's browser back here after they authenticate;
        the callback route finalizes the connection and returns to the app.

        The callback refuses any return that does not echo this attempt's `reference` as
        `state` (or `ref`). A provider that echoes a value it was given (an OAuth `state`, a
        requisition `reference`) passes `reference` to it and takes the bare URI — which an
        OAuth provider requires to match its registered redirect exactly. A provider that
        echoes nothing of ours asks for `carry_state=True`, and the nonce rides in the
        return URL itself."""
        await self.fetch_related("company")
        company_id = self.company.id if self.company else None
        base = (await get_app_config("base_url", company_id)) or ""
        uri = f"{base.rstrip('/')}/api/bank_feed/callback/{self.id}"
        if carry_state:
            if not self.reference:
                raise InternalError("A bank connect must be started before its return address is built.")
            uri = f"{uri}?{urlencode({'state': self.reference})}"
        return uri

    async def _resolve_integration(self):
        await self.fetch_related("integration")
        integration = self.integration
        if not integration:
            raise UserError(t("Select a bank-feed provider first."))
        if not await integration.supports_bank_feed():
            raise UserError(t("{name} is not a bank-feed provider.", name=integration.name))
        if not integration.enabled:
            raise UserError(
                t("Enable {name} in Integrations before connecting a bank.", name=integration.name)
            )
        return integration

    async def action_find_banks(self):
        """Populate the bank picker for providers that need an institution chosen before
        connecting (fetches the provider's institution list for the selected country and
        caches it as `BankFeedInstitution` rows the picker filters on)."""
        integration = await self._resolve_integration()
        if not await integration.bank_feed_requires_institution():
            return
        if not self.country:
            raise UserError(t("Choose a country to list its banks."))
        institutions = await integration.list_bank_institutions(self.country.upper())
        BankFeedInstitution = get_model("BankFeedInstitution")
        for inst in institutions:
            code = inst.get("code")
            if not code:
                continue
            existing = await BankFeedInstitution.filter(
                integration=integration, external_code=code, country=self.country.upper()
            ).first()
            vals = {
                "name": inst.get("name") or code,
                "bic": inst.get("bic"),
                "logo": inst.get("logo"),
            }
            if existing:
                await existing.update(**vals)
            else:
                await BankFeedInstitution.create(
                    integration=integration.id,
                    external_code=code,
                    country=self.country.upper(),
                    **vals,
                )
        return {
            "type": "notify",
            "color": "green",
            "message": t_plural("Loaded {count} bank — pick it.",
                 "Loaded {count} banks — pick yours.", count=len(institutions)),
            "reload": True,
        }

    async def action_connect(self):
        """Start the hosted connect flow and hand the user's browser to the provider's
        bank-auth page (returned as a `url` client action)."""
        integration = await self._resolve_integration()
        if await integration.bank_feed_requires_institution() and not self.institution:
            raise UserError(t("Choose your bank before connecting."))

        # Fresh CSRF/correlation token for this attempt.
        self.reference = secrets.token_urlsafe(24)
        self.status = "Connecting"
        self.error_message = None
        await self.save()

        result = await integration.create_bank_link(self)
        # The provider may have stashed handles (external id, link token) on the record.
        await self.save()

        url = (result or {}).get("url")
        if not url:
            self.status = "Error"
            self.error_message = t("The provider did not return a connect link.")
            await self.save()
            raise UserError(self.error_message)
        if result.get("expires_at"):
            self.token_expires_at = result["expires_at"]
            await self.save()
        return {"type": "url", "url": url, "target": "_blank"}

    async def action_reconnect(self):
        """Re-run consent for a lapsed/expired connection — same hosted flow."""
        return await self.action_connect()

    async def action_disconnect(self):
        """Stop syncing this connection and best-effort revoke it at the provider. Feed
        accounts are unlinked from their journals' pulls (kept for history)."""
        from fullfinity.engine.environment import is_live

        integration = await self._resolve_integration()
        # A copy shares the live database's link at the provider: revoking it there would cut
        # production's feed. The copy disconnects locally and leaves the provider alone.
        if await is_live():
            try:
                await integration.revoke_bank_link(self)
            except Exception:
                logger.exception("bank feed: provider-side revoke failed for connection %s", self.id)
        await self.fetch_related("accounts")
        for account in self.accounts or []:
            await account.update(enabled=False)
        self.status = "Expired"
        await self.save()
        return {
            "type": "notify",
            "color": "green",
            "message": t("Bank disconnected."),
            "reload": True,
        }

    def mark_error(self, message: str):
        self.status = "Error"
        self.error_message = message
