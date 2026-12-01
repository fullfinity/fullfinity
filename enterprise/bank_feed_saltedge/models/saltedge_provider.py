# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Salt Edge bank-feed provider.

Extends the shared `Integration` record with Salt Edge (Account Information API v6)
credentials and the bank-feed hooks (Salt Edge Connect hosted widget, paginated
`/transactions` pull). Guarded by `_is_saltedge()` so it only acts on the Salt Edge
integration and defers to `super()` otherwise.

Coverage: 5000+ banks across 50+ countries, including emerging markets. The wire protocol
lives in `_saltedge_api.py`.
"""

from datetime import date, datetime, timezone

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

from ._saltedge_api import SALTEDGE_BASE_URL, SaltEdgeClient, SaltEdgeError

_MODULE = "bank_feed_saltedge"

# Salt Edge error classes that mean the user must re-authorise (consent lapsed / the
# connection went inactive or was disabled at the bank) — the connection needs a reconnect.
_REAUTH_ERROR_CLASSES = frozenset(
    {"ConsentRequired", "ConnectionInactive", "ConnectionDisabled", "ConnectionNotFound"}
)


class SaltEdgeBankFeed(Model):
    _verbose_name = "Salt Edge Bank Feed"
    __inherit__ = "Integration"

    saltedge_app_id = Char(
        max_length=128,
        description="App ID",
        company_scoped=True,
        hint="A service API key from your Salt Edge dashboard (API Keys). API v6 does not "
        "accept app keys.",
    )
    saltedge_secret = Encrypted(
        description="Secret",
        company_scoped=True,
        hint="The Secret paired with your App ID.",
    )
    saltedge_private_key = Encrypted(
        description="Private Key (PEM)",
        company_scoped=True,
        hint="RSA private key whose public half is registered with Salt Edge. Every request "
        "is signed with it; a Live client must sign, so it is required before going live.",
    )

    async def _is_saltedge(self) -> bool:
        await self.fetch_related("module")
        return bool(self.module) and self.module.identifier == _MODULE

    async def _saltedge_client(self) -> SaltEdgeClient:
        if not (self.saltedge_app_id and self.saltedge_secret):
            raise UserError(t("Enter your Salt Edge App ID and Secret before connecting."))
        # One published host — the app id/secret pair decides the network. Routed through
        # api_base_url anyway so a sandbox override still reaches this provider.
        return SaltEdgeClient(
            app_id=self.saltedge_app_id,
            secret=self.saltedge_secret,
            private_key=self.saltedge_private_key or None,
            base_url=await self.api_base_url(SALTEDGE_BASE_URL, SALTEDGE_BASE_URL),
        )

    # --- capabilities ----------------------------------------------------------

    async def supports_bank_feed(self) -> bool:
        return True if await self._is_saltedge() else await super().supports_bank_feed()

    async def bank_feed_min_interval(self) -> int:
        if not await self._is_saltedge():
            return await super().bank_feed_min_interval()
        # Salt Edge throttles refreshes hard; a 6-hour floor keeps well within limits.
        return 6 * 3600

    async def enable_integration(self):
        if await self._is_saltedge() and not (self.saltedge_app_id and self.saltedge_secret):
            raise UserError(t("Enter your Salt Edge App ID and Secret before enabling."))
        await super().enable_integration()

    # --- customer --------------------------------------------------------------

    async def _saltedge_ensure_customer(self, company_id) -> str:
        """One Salt Edge customer per company, cached in the module's valstore. Created on
        first use; if Salt Edge already has it (`DuplicatedCustomer`), look it up by its
        stable per-company identifier instead."""
        env = env_ctx.get()
        store = env.valstore(_MODULE)
        # Keyed by app too: a customer belongs to one Salt Edge app, so switching a company
        # from its test app to its live one must not reuse the test app's customer id.
        key = f"customer:{self.saltedge_app_id}:{company_id}"
        cached = await store.get(key)
        if cached:
            return cached

        client = (await self._saltedge_client())
        identifier = f"ff-company-{company_id}"
        try:
            result = await client.create_customer(identifier)
            customer_id = str((result.get("data") or {}).get("id") or "")
        except SaltEdgeError as exc:
            if exc.error_class != "DuplicatedCustomer":
                raise
            customer_id = await self._saltedge_find_customer(client, identifier)
            if not customer_id:
                raise UserError(
                    t("Could not resolve the Salt Edge customer for this company.")
                )
        if customer_id:
            await store.set(key, customer_id)
        return customer_id

    @staticmethod
    async def _saltedge_find_customer(client: SaltEdgeClient, identifier: str) -> str | None:
        from_id = None
        while True:
            page = await client.list_customers(from_id=from_id)
            for customer in page.get("data", []) or []:
                if customer.get("identifier") == identifier:
                    return str(customer.get("id"))
            from_id = (page.get("meta") or {}).get("next_id")
            if not from_id:
                return None

    # --- connect ---------------------------------------------------------------

    async def create_bank_link(self, connection) -> dict:
        if not await self._is_saltedge():
            return await super().create_bank_link(connection)
        customer_id = await self._saltedge_ensure_customer(connection.company_id)
        # Echoes nothing of ours back, so the connect nonce rides in the return URL.
        redirect_uri = await connection._redirect_uri(carry_state=True)
        client = (await self._saltedge_client())
        result = await client.create_connect_session(
            customer_id=customer_id, return_to=redirect_uri
        )
        data = result.get("data") or {}
        # The hosted Connect widget lets the user pick the bank; stash the customer id so
        # the callback can resolve the connection Salt Edge created for it.
        connection.provider_data = {"customer_id": customer_id}
        expires_at = self._saltedge_parse_dt(data.get("expires_at"))
        return {"url": data.get("connect_url"), "expires_at": expires_at}

    async def finalize_bank_link(self, connection, params: dict) -> list:
        if not await self._is_saltedge():
            return await super().finalize_bank_link(connection, params)
        client = (await self._saltedge_client())
        customer_id = (connection.provider_data or {}).get("customer_id")
        if params.get("error_class"):
            # Asked for with `return_error_class`: the user left the widget without a
            # working connection (wrong credentials, cancelled, bank down).
            raise UserError(
                t("Salt Edge reports the bank connection was not completed. Please try again.")
            )
        connection_id = params.get("connection_id")
        if connection_id:
            # The id arrives in the return URL, which the browser controls. Only a connection
            # of THIS company's Salt Edge customer may be attached — another customer's under
            # the same app would feed this company someone else's bank lines.
            shown = await client.show_connection(connection_id)
            owner = str((shown.get("data") or {}).get("customer_id") or "")
            if not customer_id or owner != str(customer_id):
                raise UserError(
                    t("That bank connection does not belong to this company. Please start the "
                      "connection again.")
                )
        else:
            # Salt Edge normally appends `connection_id` to the return URL; if it did not,
            # fall back to the customer's most recently created connection.
            if not customer_id:
                raise UserError(
                    t("Missing Salt Edge connection — please start the connection again.")
                )
            connection_id = await self._saltedge_latest_connection_id(client, customer_id)
        if not connection_id:
            raise UserError(
                t("Salt Edge did not report a completed connection. Please try again.")
            )

        connection.external_id = connection_id
        # Saved HERE, by the provider that set them: the shared callback then writes only
        # the status, and the token/handle set on this record would otherwise never reach
        # the database — the connection read Connected and every pull failed for want of it.
        await connection.save()
        accounts_page = await client.list_accounts(connection_id=connection_id)
        return [self._saltedge_to_account(a) for a in accounts_page.get("data", []) or []]

    @staticmethod
    async def _saltedge_latest_connection_id(client: SaltEdgeClient, customer_id: str) -> str | None:
        connections = []
        from_id = None
        while True:
            page = await client.list_connections(customer_id=customer_id, from_id=from_id)
            connections.extend(page.get("data", []) or [])
            from_id = (page.get("meta") or {}).get("next_id")
            if not from_id:
                break
        if not connections:
            return None
        latest = max(connections, key=lambda c: c.get("created_at") or c.get("id") or "")
        return str(latest.get("id"))

    @staticmethod
    def _saltedge_to_account(a: dict) -> dict:
        extra = a.get("extra") or {}
        return {
            "external_id": str(a.get("id")),
            "name": a.get("name"),
            "type": a.get("nature"),
            "currency": a.get("currency_code"),
            "iban": extra.get("iban"),
            "account_number": extra.get("account_number"),
            "balance": a.get("balance"),
        }

    # --- pull ------------------------------------------------------------------

    async def fetch_bank_transactions(self, account, *, date_from) -> dict:
        if not await self._is_saltedge():
            return await super().fetch_bank_transactions(account, date_from=date_from)
        await account.fetch_related("connection")
        connection = account.connection
        connection_id = connection.external_id
        if not connection_id:
            raise UserError(t("Salt Edge connection is missing its provider id."))

        client = (await self._saltedge_client())
        cursor = account.sync_cursor or None
        transactions = []
        try:
            while True:
                page = await client.list_transactions(
                    connection_id=connection_id,
                    account_id=account.external_id,
                    from_id=cursor,
                )
                for txn in page.get("data", []) or []:
                    transactions.append(self._saltedge_to_txn(txn))
                next_id = (page.get("meta") or {}).get("next_id")
                if not next_id:
                    break
                cursor = next_id
        except SaltEdgeError as exc:
            if exc.error_class in _REAUTH_ERROR_CLASSES:
                await connection.update(status="Reauth Required", error_message=exc.reason)
            raise

        # The account's balance as Salt Edge last fetched it (the `balance` fetch scope).
        # Best effort: a failure here must not lose the transactions already read.
        balance = None
        balance_currency = None
        try:
            accounts_page = await client.list_accounts(connection_id=connection_id)
            for row in accounts_page.get("data", []) or []:
                if str(row.get("id")) == str(account.external_id):
                    if row.get("balance") is not None:
                        balance = float(row["balance"])
                        balance_currency = row.get("currency_code")
                    break
        except SaltEdgeError:
            pass

        return {
            "transactions": transactions,
            "cursor": str(cursor) if cursor else None,
            "balance": balance,
            "balance_currency": balance_currency,
        }

    @staticmethod
    def _saltedge_to_txn(txn: dict) -> dict:
        # Salt Edge sign already matches the statement-line convention: POSITIVE = money in
        # (credit), NEGATIVE = money out (debit). Do NOT negate.
        raw = txn.get("amount")
        amount = float(raw) if raw is not None else None
        made_on = txn.get("made_on")
        try:
            txn_date = date.fromisoformat(made_on) if made_on else None
        except (ValueError, TypeError):
            txn_date = None
        txn_id = txn.get("id")
        return {
            "external_id": str(txn_id) if txn_id is not None else None,
            "date": txn_date,
            "amount": amount,
            "currency": txn.get("currency_code"),
            "description": txn.get("description"),
            "reference": str(txn_id) if txn_id is not None else None,
            "counterparty": txn.get("description"),
            "pending": txn.get("status") == "pending",
        }

    async def revoke_bank_link(self, connection) -> None:
        if not await self._is_saltedge():
            return await super().revoke_bank_link(connection)
        if connection.external_id:
            client = (await self._saltedge_client())
            await client.delete_connection(connection.external_id)

    # --- helpers ---------------------------------------------------------------

    @staticmethod
    def _saltedge_parse_dt(value):
        if not value:
            return None
        try:
            # Salt Edge timestamps are ISO-8601; normalise a trailing Z to +00:00.
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
