# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""GoCardless Bank Account Data provider (free EU/UK open banking).

Extends the shared `Integration` record with GoCardless credentials and the bank-feed
hooks. Unlike a hosted-widget aggregator, GoCardless requires the bank (institution)
chosen up front, then redirects the user to the bank's own authorisation page via a
requisition; booked transactions are pulled per account afterwards. Guarded by
`_is_gocardless()` so it only acts on the GoCardless integration and defers to `super()`
otherwise.

Coverage: 2500+ banks across 31 EU/UK countries. The wire protocol lives in
`_gocardless_api.py`; the short-lived bearer token is minted here and cached across
workers in the module valstore.
"""

from datetime import date, datetime, timezone

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

from ._gocardless_api import GOCARDLESS_BASE_URL, GoCardlessClient, GoCardlessError

_MODULE = "bank_feed_gocardless"

# Balance types worth reporting, in preference order. BOOKED first: the sync holds this
# balance against the statements, which carry booked transactions only, so an available
# balance (which nets pending card holds and can include an overdraft facility) would read
# as a reconciliation difference that is no such thing.
_BALANCE_PREFERENCE = ("interimBooked", "closingBooked", "expected", "interimAvailable")


class GoCardlessBankFeed(Model):
    _verbose_name = "GoCardless Bank Feed"
    __inherit__ = "Integration"

    gocardless_secret_id = Encrypted(
        description="Secret ID",
        company_scoped=True,
        hint="From your GoCardless Bank Account Data dashboard (User Secrets).",
    )
    gocardless_secret_key = Encrypted(
        description="Secret Key",
        company_scoped=True,
        hint="The secret key paired with your Secret ID.",
    )

    async def _is_gocardless(self) -> bool:
        await self.fetch_related("module")
        return bool(self.module) and self.module.identifier == _MODULE

    async def _gocardless_base_url(self) -> str:
        # Single published host — the sandbox is reached via institution
        # SANDBOXFINANCE_SFIN0000, not a separate host. Routed through api_base_url anyway
        # so a sandbox override still reaches this provider.
        return await self.api_base_url(GOCARDLESS_BASE_URL, GOCARDLESS_BASE_URL)

    async def _gocardless_access_token(self) -> str:
        """Bearer token minted from the API credentials, cached across workers in the
        valstore until ~1 min before it expires."""
        if not (self.gocardless_secret_id and self.gocardless_secret_key):
            raise UserError(t("Enter your GoCardless Secret ID and Secret Key before connecting."))
        env = env_ctx.get()
        store = env.valstore(_MODULE)
        key = f"token:{self.gocardless_secret_id[-8:]}"
        cached = await store.get(key)
        if cached:
            return cached
        client = GoCardlessClient(base_url=(await self._gocardless_base_url()))
        data = await client.new_token(self.gocardless_secret_id, self.gocardless_secret_key)
        token = data.get("access")
        ttl = max(int(data.get("access_expires", 86400)) - 60, 60)
        if token:
            await store.set(key, token, ttl=ttl)
        return token

    async def _gocardless_client(self) -> GoCardlessClient:
        return GoCardlessClient(base_url=(await self._gocardless_base_url()), token=await self._gocardless_access_token())

    # --- capabilities ----------------------------------------------------------

    async def supports_bank_feed(self) -> bool:
        return True if await self._is_gocardless() else await super().supports_bank_feed()

    async def bank_feed_requires_institution(self) -> bool:
        # Requisitions require an institution id up front — there is no hosted bank picker.
        if await self._is_gocardless():
            return True
        return await super().bank_feed_requires_institution()

    async def bank_feed_min_interval(self) -> int:
        if not await self._is_gocardless():
            return await super().bank_feed_min_interval()
        # The transactions endpoint is capped at 10 pulls/day/account; 12h → 2 pulls/day
        # leaves generous headroom for manual "Sync Now".
        return 43200

    async def enable_integration(self):
        if await self._is_gocardless() and not (self.gocardless_secret_id and self.gocardless_secret_key):
            raise UserError(t("Enter your GoCardless Secret ID and Secret Key before enabling."))
        await super().enable_integration()

    # --- institutions ----------------------------------------------------------

    async def list_bank_institutions(self, country: str) -> list:
        if not await self._is_gocardless():
            return await super().list_bank_institutions(country)
        client = await self._gocardless_client()
        institutions = await client.list_institutions(country.lower())
        return [
            {
                "code": inst.get("id"),
                "name": inst.get("name"),
                "bic": inst.get("bic"),
                "logo": inst.get("logo"),
            }
            for inst in (institutions or [])
        ]

    # --- connect ---------------------------------------------------------------

    async def create_bank_link(self, connection) -> dict:
        if not await self._is_gocardless():
            return await super().create_bank_link(connection)
        await connection.fetch_related("institution")
        institution = connection.institution
        if not institution:
            raise UserError(t("Choose a bank first."))
        redirect_uri = await connection._redirect_uri()
        client = await self._gocardless_client()
        result = await client.create_requisition(
            institution_id=institution.external_code,
            redirect=redirect_uri,
            reference=connection.reference,
            user_language="EN",
        )
        connection.external_id = result.get("id")
        return {"url": result.get("link")}

    async def finalize_bank_link(self, connection, params: dict) -> list:
        if not await self._is_gocardless():
            return await super().finalize_bank_link(connection, params)
        client = await self._gocardless_client()
        requisition = await client.get_requisition(connection.external_id)
        if requisition.get("status") != "LN":
            raise UserError(t("Bank authorisation not completed — please try again."))
        accounts = []
        for account_id in requisition.get("accounts", []) or []:
            # Skip /balances/ here — save the daily quota; balance is fetched during sync.
            meta = await client.get_account(account_id)
            details = await client.get_account_details(account_id)
            accounts.append(self._gocardless_to_account(account_id, meta, details))
        return accounts

    @staticmethod
    def _gocardless_to_account(account_id: str, meta: dict, details: dict) -> dict:
        account = (details or {}).get("account") or {}
        meta = meta or {}
        return {
            "external_id": account_id,
            "name": account.get("name") or meta.get("owner_name") or meta.get("iban"),
            "iban": meta.get("iban"),
            "currency": meta.get("currency"),
            "type": account.get("product"),
        }

    # --- pull ------------------------------------------------------------------

    async def fetch_bank_transactions(self, account, *, date_from) -> dict:
        if not await self._is_gocardless():
            return await super().fetch_bank_transactions(account, date_from=date_from)
        await account.fetch_related("connection")
        connection = account.connection
        client = await self._gocardless_client()

        if isinstance(date_from, (date, datetime)):
            df = date_from.isoformat()[:10]
        else:
            df = str(date_from)[:10] if date_from else None

        try:
            payload = await client.get_transactions(account.external_id, date_from=df)
        except GoCardlessError as exc:
            # 429 (rate limit): let it propagate untouched so the backbone advances the
            # per-account throttle gate. An expired requisition/consent needs re-auth.
            if exc.status_code in (401, 403) or "expired" in (exc.reason or "").lower():
                await connection.update(status="Reauth Required", error_message=exc.reason)
            raise

        booked = ((payload.get("transactions") or {}).get("booked")) or []
        transactions = [self._gocardless_to_txn(txn) for txn in booked]

        balance = None
        balance_currency = None
        try:
            bal_payload = await client.get_balances(account.external_id)
            balance, balance_currency = self._gocardless_pick_balance(bal_payload)
        except GoCardlessError:
            # Balance is best-effort — a failure here must not lose the transactions.
            pass

        return {
            "transactions": transactions,
            "cursor": None,
            "balance": balance,
            "balance_currency": balance_currency,
        }

    @staticmethod
    def _gocardless_to_txn(txn: dict) -> dict:
        # GoCardless sign: NEGATIVE = money out (debit), POSITIVE = money in — which is
        # already the statement-line convention, so DO NOT negate. Amounts are strings.
        amount_obj = txn.get("transactionAmount") or {}
        raw = amount_obj.get("amount")
        amount = float(raw) if raw is not None else None
        # Statement lines are dated when the bank BOOKED them (that is what a bank statement
        # lists and its running balance follows). Some banks send only a booking timestamp,
        # or only a value date, on a booked entry — dropping those lost real movements.
        booking = (
            txn.get("bookingDate")
            or (txn.get("bookingDateTime") or "")[:10]
            or txn.get("valueDate")
            or (txn.get("valueDateTime") or "")[:10]
        )
        try:
            txn_date = date.fromisoformat(booking) if booking else None
        except ValueError:
            txn_date = None
        # The dedupe key is GoCardless's OWN id. `transactionId` is the bank's: optional,
        # not guaranteed unique, and free to change between pending and booked — two real
        # movements sharing one would import as one, and a reissued one would import twice.
        # It stays on the line as the reference. Lines imported before this keyed on
        # `transactionId`, so it is offered as a previous id: the sync recognises such a
        # line and re-keys it rather than importing the transaction again.
        bank_id = txn.get("transactionId")
        external_id = txn.get("internalTransactionId") or bank_id
        previous_ids = [bank_id] if bank_id and bank_id != external_id else []
        counterparty = txn.get("creditorName") or txn.get("debtorName")
        description = txn.get("remittanceInformationUnstructured") or counterparty
        return {
            "external_id": external_id,
            "date": txn_date,
            "amount": amount,
            "currency": amount_obj.get("currency"),
            "description": description,
            "reference": bank_id or external_id,
            "counterparty": counterparty,
            "pending": False,
            "previous_ids": previous_ids,
        }

    @staticmethod
    def _gocardless_pick_balance(payload: dict):
        balances = (payload or {}).get("balances") or []
        chosen = None
        for preferred in _BALANCE_PREFERENCE:
            for entry in balances:
                if entry.get("balanceType") == preferred:
                    chosen = entry
                    break
            if chosen:
                break
        if not chosen:
            return None, None
        amount_obj = chosen.get("balanceAmount") or {}
        raw = amount_obj.get("amount")
        return (float(raw) if raw is not None else None), amount_obj.get("currency")

    async def revoke_bank_link(self, connection) -> None:
        if not await self._is_gocardless():
            return await super().revoke_bank_link(connection)
        if connection.external_id:
            client = await self._gocardless_client()
            await client.delete_requisition(connection.external_id)
