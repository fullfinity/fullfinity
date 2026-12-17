# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""TrueLayer bank-feed provider.

Extends the shared `Integration` record with TrueLayer credentials and the bank-feed
hooks (hosted open-banking dialog connect, Data API v1 transaction pull). Guarded by
`_is_truelayer()` so it only acts on the TrueLayer integration and defers to `super()`
otherwise.

Coverage: UK banks (open banking + OAuth providers). Unlike aggregators with a JSON connect API, TrueLayer's
connect is a plain OAuth redirect the provider *builds* — no server round-trip to start
it. The wire protocol lives in `_truelayer_api.py`.
"""

from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from fullfinity.engine.base import *

from ._truelayer_api import (
    TRUELAYER_API_PRODUCTION,
    TRUELAYER_API_SANDBOX,
    TRUELAYER_AUTH_PRODUCTION,
    TRUELAYER_AUTH_SANDBOX,
    TrueLayerClient,
    TrueLayerError,
)

_MODULE = "bank_feed_truelayer"

# Consent under PSD2 SCA lasts at most 90 days before the user must re-authenticate.
_CONSENT_DAYS = 90

# The hosted dialog's scope + provider filter. `offline_access` is required for the
# refresh token; the provider filter covers UK open-banking + OAuth banks.
_SCOPE = "info accounts balance transactions offline_access"
_PROVIDERS = "uk-ob-all uk-oauth-all"
# TrueLayer's Mock Bank exists only in the sandbox and is offered only when asked for — without
# it a Test-mode connect has no bank anyone can log in to.
_SANDBOX_PROVIDERS = f"uk-cs-mock {_PROVIDERS}"

# The ONE return address registered in the TrueLayer Console (see routes/callback.py).
_CALLBACK_PATH = "/api/bank_feed/truelayer/callback"


class TrueLayerBankFeed(Model):
    _verbose_name = "TrueLayer Bank Feed"
    __inherit__ = "Integration"

    truelayer_client_id = Char(
        max_length=128,
        description="Client ID",
        company_scoped=True,
        hint="From your TrueLayer console (Settings → Client credentials).",
    )
    truelayer_client_secret = Encrypted(
        description="Client Secret",
        company_scoped=True,
        hint="The client secret for the selected environment (Sandbox or Production).",
    )
    # TrueLayer refuses a redirect_uri that is not registered, exactly, in its Console — and
    # the address is fixed by this module, so it is shown rather than typed.
    truelayer_redirect_uri = Char(
        description="Redirect URI",
        hint="Add this address to Allowed redirect URIs in the TrueLayer Console.",
        calculate="calc_truelayer_redirect_uri",
        store=False,
    )

    @Model.calculate()
    async def calc_truelayer_redirect_uri(self):
        base = (await get_app_config("base_url") or "").rstrip("/")
        for record in self:
            record.truelayer_redirect_uri = f"{base}{_CALLBACK_PATH}"

    async def _truelayer_return_uri(self, connection) -> str:
        """The fixed, Console-registered return address — identical for the auth link and
        the code exchange, as OAuth requires. The connection is found again by `state`."""
        await connection.fetch_related("company")
        base = (await get_app_config("base_url", connection.company.id if connection.company else None)) or ""
        return f"{base.rstrip('/')}{_CALLBACK_PATH}"

    async def _is_truelayer(self) -> bool:
        await self.fetch_related("module")
        return bool(self.module) and self.module.identifier == _MODULE

    async def _truelayer_hosts(self) -> tuple:
        # Two hosts, one mode: a sandbox override points both at the stub, which is what
        # lets a mock serve the token exchange and the data API on one port.
        return (
            await self.api_base_url(TRUELAYER_AUTH_SANDBOX, TRUELAYER_AUTH_PRODUCTION),
            await self.api_base_url(TRUELAYER_API_SANDBOX, TRUELAYER_API_PRODUCTION),
        )

    def _truelayer_creds(self) -> tuple:
        if not (self.truelayer_client_id and self.truelayer_client_secret):
            raise UserError(t("Enter your TrueLayer Client ID and Client Secret before connecting."))
        return self.truelayer_client_id, self.truelayer_client_secret

    async def _truelayer_client(self) -> TrueLayerClient:
        auth_host, api_host = (await self._truelayer_hosts())
        return TrueLayerClient(auth_host=auth_host, api_host=api_host)

    @staticmethod
    def _truelayer_aware(dt):
        """Normalise a stored Datetime to a tz-aware UTC value for safe comparison."""
        if dt is None:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt

    # --- capabilities ----------------------------------------------------------

    async def supports_bank_feed(self) -> bool:
        return True if await self._is_truelayer() else await super().supports_bank_feed()

    async def bank_feed_min_interval(self) -> int:
        if not await self._is_truelayer():
            return await super().bank_feed_min_interval()
        # EU banks cap non-user-initiated calls hard (~4/day/endpoint); pull twice a day.
        return 43200

    async def enable_integration(self):
        if await self._is_truelayer() and not (self.truelayer_client_id and self.truelayer_client_secret):
            raise UserError(t("Enter your TrueLayer Client ID and Client Secret before enabling."))
        await super().enable_integration()

    # --- connect ---------------------------------------------------------------

    async def create_bank_link(self, connection) -> dict:
        if not await self._is_truelayer():
            return await super().create_bank_link(connection)
        # No API call — the connect is a plain OAuth redirect to the hosted bank dialog,
        # which lets the user pick their bank itself.
        client_id, _secret = self._truelayer_creds()
        auth_host, _api_host = (await self._truelayer_hosts())
        redirect_uri = await self._truelayer_return_uri(connection)
        query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "scope": _SCOPE,
                "redirect_uri": redirect_uri,
                "providers": _PROVIDERS if self.integration_mode == "Live" else _SANDBOX_PROVIDERS,
                "state": connection.reference or "",
            }
        )
        return {"url": f"{auth_host}/?{query}"}

    async def finalize_bank_link(self, connection, params: dict) -> list:
        if not await self._is_truelayer():
            return await super().finalize_bank_link(connection, params)
        code = params.get("code")
        if not code:
            raise UserError(t("TrueLayer did not return an authorization code. Please try connecting again."))

        client_id, client_secret = self._truelayer_creds()
        # Must be the SAME redirect_uri used to build the auth link.
        redirect_uri = await self._truelayer_return_uri(connection)
        client = (await self._truelayer_client())
        token = await client.exchange_code(
            client_id=client_id,
            client_secret=client_secret,
            code=code,
            redirect_uri=redirect_uri,
        )

        now = datetime.now(timezone.utc)
        connection.access_token = token.get("access_token")
        connection.refresh_token = token.get("refresh_token")
        expires_in = int(token.get("expires_in") or 0)
        connection.token_expires_at = now + timedelta(seconds=expires_in)
        connection.consent_expires_at = now + timedelta(days=_CONSENT_DAYS)
        # Saved HERE, by the provider that set them: the shared callback then writes only
        # the status, and the token/handle set on this record would otherwise never reach
        # the database — the connection read Connected and every pull failed for want of it.
        await connection.save()

        accounts = await client.get_accounts(connection.access_token)
        return [self._truelayer_to_account(a) for a in accounts.get("results", [])]

    @staticmethod
    def _truelayer_to_account(a: dict) -> dict:
        number = a.get("account_number") or {}
        return {
            "external_id": a.get("account_id"),
            "name": a.get("display_name"),
            "iban": number.get("iban"),
            "account_number": number.get("number"),
            "type": a.get("account_type"),
            "currency": a.get("currency"),
        }

    # --- tokens ----------------------------------------------------------------

    async def _truelayer_do_refresh(self, connection) -> str:
        """Unconditionally mint a fresh access token from the stored refresh token and
        persist the rotated tokens back onto the connection."""
        client_id, client_secret = self._truelayer_creds()
        client = (await self._truelayer_client())
        try:
            token = await client.refresh_access_token(
                client_id=client_id,
                client_secret=client_secret,
                refresh_token=connection.refresh_token,
            )
        except TrueLayerError as exc:
            # A refused refresh (`invalid_grant`: the consent lapsed or was revoked at the
            # bank) cannot be retried into working — only the user, back at their bank, can.
            # Left Connected, the feed would fail every pull with nobody asked to act.
            if exc.status_code in (400, 401, 403):
                await connection.update(status="Reauth Required", error_message=exc.reason)
            raise
        now = datetime.now(timezone.utc)
        connection.access_token = token.get("access_token")
        if token.get("refresh_token"):
            connection.refresh_token = token.get("refresh_token")
        expires_in = int(token.get("expires_in") or 0)
        connection.token_expires_at = now + timedelta(seconds=expires_in)
        await connection.save()
        return connection.access_token

    async def _truelayer_access_token(self, connection) -> str:
        """A currently-valid access token — the stored one if unexpired, else refreshed."""
        expires = self._truelayer_aware(connection.token_expires_at)
        now = datetime.now(timezone.utc)
        if connection.access_token and expires and expires > now:
            return connection.access_token
        return await self._truelayer_do_refresh(connection)

    # --- pull ------------------------------------------------------------------

    async def fetch_bank_transactions(self, account, *, date_from) -> dict:
        if not await self._is_truelayer():
            return await super().fetch_bank_transactions(account, date_from=date_from)
        await account.fetch_related("connection")
        connection = account.connection
        if not connection:
            raise UserError(t("TrueLayer account is not linked to a connection."))

        client = (await self._truelayer_client())
        token = await self._truelayer_access_token(connection)
        # TrueLayer's window, not a date anyone reads: its documented date-range error does
        # not say whether a `to` past the UTC day is refused, and a company ahead of UTC would
        # send one every evening. The UTC day can never be in its future, and a transaction
        # dated later is fetched by the next sync, whose window starts from an overlap.
        utc_day = utc_now().date()  # server-date: TrueLayer's window; never a day past UTC
        date_to = utc_day.isoformat()
        df = min(date_from or utc_day, utc_day).isoformat()

        try:
            page = await client.get_transactions(
                token, account.external_id, date_from=df, date_to=date_to
            )
        except TrueLayerError as exc:
            if exc.status_code == 401:
                # Token rejected despite our expiry check — refresh once and retry.
                token = await self._truelayer_do_refresh(connection)
                page = await client.get_transactions(
                    token, account.external_id, date_from=df, date_to=date_to
                )
            elif exc.status_code == 403:
                # Consent revoked/expired (access_denied) — needs a fresh connect.
                await connection.update(status="Reauth Required", error_message=exc.reason)
                raise
            else:
                raise

        transactions = [self._truelayer_to_txn(txn) for txn in page.get("results", [])]

        # Current balance for this account (best effort).
        balance = None
        balance_currency = None
        try:
            bal = await client.get_balance(token, account.external_id)
            results = bal.get("results") or []
            if results:
                balance = results[0].get("current")
                balance_currency = results[0].get("currency")
        except TrueLayerError:
            pass

        return {
            "transactions": transactions,
            "cursor": None,  # no server cursor — the from/to window bounds the pull
            "balance": balance,
            "balance_currency": balance_currency,
        }

    @staticmethod
    def _truelayer_to_txn(txn: dict) -> dict:
        external_id = txn.get("normalised_provider_transaction_id") or txn.get("transaction_id")
        # TrueLayer's bank-account `amount` is ALREADY signed to the statement-line
        # convention (negative = money out, positive = money in) — do NOT negate it.
        raw = txn.get("amount")
        amount = float(raw) if raw is not None else None
        ts = txn.get("timestamp")
        txn_date = None
        if ts:
            try:
                txn_date = datetime.fromisoformat(ts.replace("Z", "+00:00")).date()
            except ValueError:
                txn_date = None
        return {
            "external_id": external_id,
            "date": txn_date,
            "amount": amount,
            "currency": txn.get("currency"),
            "description": txn.get("description"),
            "reference": external_id,
            "counterparty": txn.get("merchant_name"),
            "pending": False,
        }

    async def revoke_bank_link(self, connection) -> None:
        if not await self._is_truelayer():
            return await super().revoke_bank_link(connection)
        # TrueLayer exposes no consent-revoke endpoint — disconnecting locally is enough.
        return None
