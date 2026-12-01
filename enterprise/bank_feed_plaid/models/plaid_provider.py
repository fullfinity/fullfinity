# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Plaid bank-feed provider.

Extends the shared `Integration` record with Plaid credentials and the bank-feed hooks
(Hosted Link connect, `/transactions/sync` pull). Guarded by `_is_plaid()` so it only
acts on the Plaid integration and defers to `super()` otherwise.

Coverage: US, Canada, UK, and much of the EU. The wire protocol lives in `_plaid_api.py`.
"""

from datetime import date, datetime, timezone

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

from ._plaid_api import (
    PLAID_COUNTRIES,
    PLAID_PRODUCTION,
    PLAID_SANDBOX,
    PlaidClient,
    PlaidError,
    public_token_from_link_get,
)

_MODULE = "bank_feed_plaid"


class PlaidBankFeed(Model):
    _verbose_name = "Plaid Bank Feed"
    __inherit__ = "Integration"

    plaid_client_id = Char(
        max_length=64,
        description="Client ID",
        company_scoped=True,
        hint="From your Plaid dashboard (Team Settings → Keys).",
    )
    plaid_secret = Encrypted(
        description="Secret",
        company_scoped=True,
        hint="The secret for the selected environment (Sandbox or Production).",
    )

    async def _is_plaid(self) -> bool:
        await self.fetch_related("module")
        return bool(self.module) and self.module.identifier == _MODULE

    async def _plaid_base_url(self) -> str:
        return await self.api_base_url(PLAID_SANDBOX, PLAID_PRODUCTION)

    async def _plaid_client(self) -> PlaidClient:
        if not (self.plaid_client_id and self.plaid_secret):
            raise UserError(t("Enter your Plaid Client ID and Secret before connecting."))
        return PlaidClient(client_id=self.plaid_client_id, secret=self.plaid_secret, base_url=(await self._plaid_base_url()))

    # --- capabilities ----------------------------------------------------------

    async def supports_bank_feed(self) -> bool:
        return True if await self._is_plaid() else await super().supports_bank_feed()

    async def bank_feed_min_interval(self) -> int:
        if not await self._is_plaid():
            return await super().bank_feed_min_interval()
        # Plaid's /transactions/sync limit is generous (50/min per item); hourly is plenty.
        return 3600

    async def enable_integration(self):
        if await self._is_plaid() and not (self.plaid_client_id and self.plaid_secret):
            raise UserError(t("Enter your Plaid Client ID and Secret before enabling."))
        await super().enable_integration()

    # --- connect ---------------------------------------------------------------

    def _plaid_country_codes(self, connection) -> list:
        if connection.country:
            return [connection.country.upper()]
        return PLAID_COUNTRIES

    async def create_bank_link(self, connection) -> dict:
        if not await self._is_plaid():
            return await super().create_bank_link(connection)
        client = (await self._plaid_client())
        # Echoes nothing of ours back, so the connect nonce rides in the return URL.
        redirect_uri = await connection._redirect_uri(carry_state=True)
        result = await client.link_token_create(
            client_name="Fullfinity",
            client_user_id=f"ff-{connection.company_id}-{connection.id}",
            country_codes=self._plaid_country_codes(connection),
            completion_redirect_uri=redirect_uri,
            hosted=True,
        )
        # Hosted Link has no client callback; stash the link token so the callback can
        # read the resulting public token via /link/token/get.
        connection.provider_data = {"link_token": result.get("link_token")}
        return {"url": result.get("hosted_link_url")}

    async def finalize_bank_link(self, connection, params: dict) -> list:
        if not await self._is_plaid():
            return await super().finalize_bank_link(connection, params)
        client = (await self._plaid_client())
        link_token = (connection.provider_data or {}).get("link_token")
        if not link_token:
            raise UserError(t("Missing Plaid link token — please start the connection again."))

        session = await client.link_token_get(link_token)
        public_token = public_token_from_link_get(session)
        if not public_token:
            raise UserError(t("Plaid did not report a completed connection. Please try again."))

        exchange = await client.item_public_token_exchange(public_token)
        connection.access_token = exchange.get("access_token")
        connection.external_id = exchange.get("item_id")
        # Saved HERE, by the provider that set them: the shared callback then writes only
        # the status, and the token/handle set on this record would otherwise never reach
        # the database — the connection read Connected and every pull failed for want of it.
        await connection.save()

        accounts = await client.accounts_get(connection.access_token)
        return [self._plaid_to_account(a) for a in accounts.get("accounts", [])]

    @staticmethod
    def _plaid_to_account(a: dict) -> dict:
        balances = a.get("balances") or {}
        return {
            "external_id": a.get("account_id"),
            "name": a.get("name") or a.get("official_name"),
            "mask": a.get("mask"),
            "type": a.get("subtype") or a.get("type"),
            "currency": balances.get("iso_currency_code"),
            "balance": PlaidBankFeed._plaid_signed_balance(a),
        }

    @staticmethod
    def _plaid_signed_balance(a: dict):
        """The account's booked balance in the statement convention (what the account
        holds; negative when it is owed). Plaid reports `current` for a credit card or loan
        as the amount OWED, a positive number — taken as is, a card with 500 outstanding
        read as 500 in hand, the opposite of its statements' running balance."""
        current = (a.get("balances") or {}).get("current")
        if current is None:
            return None
        return -float(current) if a.get("type") in ("credit", "loan") else float(current)

    # --- pull ------------------------------------------------------------------

    async def fetch_bank_transactions(self, account, *, date_from) -> dict:
        if not await self._is_plaid():
            return await super().fetch_bank_transactions(account, date_from=date_from)
        await account.fetch_related("connection")
        connection = account.connection
        access_token = connection.access_token
        if not access_token:
            raise UserError(t("Plaid connection is missing its access token."))

        client = (await self._plaid_client())
        cursor = account.sync_cursor or None
        transactions = []
        modified = []
        removed = []
        balance = None
        balance_currency = None
        while True:
            try:
                page = await client.transactions_sync(access_token, cursor=cursor)
            except PlaidError as exc:
                if exc.error_code == "ITEM_LOGIN_REQUIRED":
                    await connection.update(status="Reauth Required", error_message=exc.reason)
                raise
            for txn in page.get("added", []):
                if txn.get("account_id") != account.external_id:
                    continue
                transactions.append(self._plaid_to_txn(txn))
            # The sync cursor reports a correction once and moves past it, so corrections
            # are handed on, not dropped: `modified` carries the transaction as it now
            # stands, `removed` the ids the bank withdrew.
            for txn in page.get("modified", []):
                if txn.get("account_id") != account.external_id:
                    continue
                modified.append(self._plaid_to_txn(txn))
            for gone in page.get("removed", []):
                if gone.get("account_id") not in (None, account.external_id):
                    continue
                if gone.get("transaction_id"):
                    removed.append(gone["transaction_id"])
            cursor = page.get("next_cursor") or cursor
            if not page.get("has_more"):
                break

        # Current balance for this account (best effort).
        try:
            accounts = await client.accounts_get(access_token)
            for a in accounts.get("accounts", []):
                if a.get("account_id") == account.external_id:
                    bal = a.get("balances") or {}
                    balance = self._plaid_signed_balance(a)
                    balance_currency = bal.get("iso_currency_code")
                    break
        except PlaidError:
            pass

        return {
            "transactions": transactions,
            "modified": modified,
            "removed": removed,
            "cursor": cursor,
            "balance": balance,
            "balance_currency": balance_currency,
        }

    @staticmethod
    def _plaid_to_txn(txn: dict) -> dict:
        # Plaid sign: POSITIVE = money OUT, NEGATIVE = money IN. The statement-line
        # convention is the opposite (+ deposit / − withdrawal), so negate.
        raw = txn.get("amount")
        amount = -float(raw) if raw is not None else None
        d = txn.get("date")
        try:
            txn_date = date.fromisoformat(d) if d else None
        except ValueError:
            txn_date = None
        return {
            "external_id": txn.get("transaction_id"),
            "date": txn_date,
            "amount": amount,
            "currency": txn.get("iso_currency_code") or txn.get("unofficial_currency_code"),
            "description": txn.get("merchant_name") or txn.get("name"),
            "reference": txn.get("transaction_id"),
            "counterparty": txn.get("merchant_name"),
            "pending": bool(txn.get("pending")),
        }

    async def revoke_bank_link(self, connection) -> None:
        if not await self._is_plaid():
            return await super().revoke_bank_link(connection)
        if connection.access_token:
            client = (await self._plaid_client())
            await client.item_remove(connection.access_token)
