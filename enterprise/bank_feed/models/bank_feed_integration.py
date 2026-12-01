# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Bank-feed backbone — the provider-agnostic hook contract on `Integration`.

Bank feeds follow the same shape as the payment and shipping integrations: one shared
`Integration` record per aggregator (Plaid, Salt Edge, GoCardless, TrueLayer, Basiq),
per-company credentials via `company_scoped`, and provider behaviour grafted on with
`__inherit__ = "Integration"` cooperative overrides. A provider guards each hook with
its own `_is_<provider>()` check and defers to `super()` when the integration isn't its
own — so multiple aggregators extend the one model without colliding.

This backbone owns:
  * the `Bank Feed` integration category + the shared sandbox/production mode,
  * the hook contract every aggregator implements (capabilities, connect, fetch),
  * the connect (hosted-redirect) orchestration used by `BankFeedConnection`,
  * the scheduled per-account sync (throttled — aggregators cap daily pulls hard).

The wire protocol for each aggregator lives in its own module's `_<provider>_api.py`.
"""

from datetime import datetime, timedelta, timezone

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

_MODULE = "bank_feed"


class BankFeedIntegration(Model):
    _verbose_name = "Bank Feed Integration"
    __inherit__ = "Integration"

    @Model.calculate()
    async def calc_supports_test_mode(self):
        """Aggregators run test banks in a sandbox, so the Mode / Sandbox URL controls
        (declared on `Integration`) apply to every bank-feed provider."""
        await super().calc_supports_test_mode()
        # A bank-feed provider, not anything filed under Banking: the catalogue shelf says
        # nothing about what an integration can do (exchange-rate sync used to share it and
        # has no sandbox), so this asks the provider's own code.
        for record in self:
            if await record.supports_bank_feed():
                record.supports_test_mode = True

    # ------------------------------------------------------------------ discovery

    async def available_bank_feed_integrations(cls):
        """Enabled bank-feed integrations — the providers a user can connect a bank
        through. Used to populate the connection form's provider picker."""
        return await get_model("Integration").providers("bank_feed")

    async def _is_bank_feed(self) -> bool:
        """A bank-feed provider — not merely one filed under Banking. Exchange-rate sync was
        filed beside the feeds, and reading the category here let this module's `sync_now`
        take over the rate sync's Sync Now (whichever override was composed first won)."""
        return await self.supports_bank_feed()

    # ------------------------------------------------------- capability probes

    async def supports_bank_feed(self) -> bool:
        """True on a provider that implements the bank-feed hooks. Base default False
        so a non-bank integration answering the same MRO chain stays inert.

        The CODE's answer, which a provider gives for its own record. Discovery asks the
        manifest's (`provides: [bank_feed]`); `check --only integrations` fails a module
        that overrides this without declaring that, so the two cannot drift."""
        return False

    async def bank_feed_requires_institution(self) -> bool:
        """True when the provider needs the bank chosen BEFORE the redirect (no hosted
        bank-picker) — e.g. GoCardless requisitions require an institution id. False
        for providers whose hosted widget lets the user pick the bank (Plaid, Salt
        Edge, TrueLayer, Basiq), so the connection form hides the institution picker."""
        return False

    async def list_bank_institutions(self, country: str) -> list:
        """Banks selectable for `country` (ISO-3166 alpha-2). Only providers that
        require an up-front institution return a list; the rest return [] because
        their hosted widget presents the bank list itself.
        → [{"code", "name", "bic", "logo"}]."""
        return []

    async def bank_feed_min_interval(self) -> int:
        """Minimum seconds between transaction pulls for one account. Aggregators cap
        daily pulls hard (GoCardless 10/day, TrueLayer 4/day non-user-initiated), so
        the scheduled sync must self-throttle — the shared integration cron ticks every
        10 minutes and would otherwise burn a day's quota in under two hours. Providers
        with looser limits override lower; the safe default is 6 hours."""
        return 6 * 3600

    # ------------------------------------------------------------ connect hooks

    async def create_bank_link(self, connection) -> dict:
        """Start a hosted connect session for `connection` and return where to send the
        user's browser. The provider builds the session from the connection's
        `institution`/`country`/`reference` and the `redirect_uri` (its callback route),
        persisting any provider handle it will need at finalize time (external id,
        link/requisition id) back onto `connection`.

        The return MUST carry `connection.reference` back as `state` or `ref` — the callback
        finalizes nothing without it. Hand it to the provider when it echoes a value
        (OAuth `state`, a requisition reference); otherwise build the return address with
        `connection._redirect_uri(carry_state=True)`.

        → {"url": str, "expires_at": datetime|None}. `url` is the hosted bank-auth page.
        """
        raise NotImplementedError

    async def finalize_bank_link(self, connection, params: dict) -> list:
        """Complete the connect after the user returns to the callback route. `params`
        is the callback query (auth code, requisition ref, …). The provider exchanges
        it for durable access, marks the connection Connected, and returns the bank
        accounts discovered under it.

        → [{"external_id", "name", "iban", "mask", "currency", "type", "balance"}].
        """
        raise NotImplementedError

    async def fetch_bank_transactions(self, account, *, date_from) -> dict:
        """Pull booked transactions for one `BankFeedAccount`. `date_from` bounds a
        first/overlapping window (providers with a server cursor ignore it and use
        `account.sync_cursor`). Amounts MUST be normalised to the statement-line
        convention — POSITIVE for money in (deposit), NEGATIVE for money out.

        → {"transactions": [{"external_id", "date" (date), "amount" (signed float),
              "currency", "description", "reference", "counterparty", "pending",
              "previous_ids" (optional)}],
           "cursor": str|None, "balance": float|None, "balance_currency": str|None,
           "modified": [same shape as transactions] (optional),
           "removed": [external_id, ...] (optional)}.

        `external_id` is the dedupe key and must be UNIQUE and STABLE for the life of the
        transaction — the aggregator's own id, never a bank-supplied reference that can be
        absent, reused or reissued (put that in `reference`). A provider that changes which
        id it keys on lists the id(s) an earlier version used under `previous_ids` (optional
        list of str): a line stored under one of them is recognised instead of imported a
        second time, and re-keyed to `external_id`. A previous id is never claimed while
        another transaction in the same pull answers to it.

        `balance` is the BOOKED balance in the same convention (negative when the account
        is owed, e.g. a card), held against the statements after each sync. `modified` and
        `removed` are for providers that report a correction to a transaction they already
        sent: an unsettled imported line follows the correction; a settled one is left as
        reconciled and recorded on the account for review.
        """
        raise NotImplementedError

    async def refresh_bank_connection(self, connection) -> None:
        """Ask the provider to pull fresh data on a still-valid connection (a no-op for
        providers that always return live data on read). Base does nothing."""
        return None

    async def revoke_bank_link(self, connection) -> None:
        """Best-effort tear-down of the provider-side connection when the user
        disconnects (delete the requisition / remove the item / revoke consent). Base
        does nothing — a provider that leaves a dangling authorization is not fatal, so
        failures here are swallowed by the caller."""
        return None

    async def bank_connection_status(self, connection) -> str:
        """Provider's current view of the connection's health, mapped to a
        `BankFeedConnection.status` value. Base returns the stored status unchanged."""
        return connection.status

    # ----------------------------------------------------------- cron + manual

    async def sync_bank_feed(cls):
        """Scheduled sync, driven by the shared `cron_integration` fan-out (every
        bank-feed provider sets `cron_sync_method: sync_bank_feed`). It syncs every
        connected account that is *due* — `next_sync_after` gates each account (the
        aggregators cap daily pulls hard, and it also makes this naturally idempotent:
        the fan-out calls this once per enabled provider, and after the first call
        advances the gate the rest find nothing due and no-op). No dedup guard needed.
        """
        from ._statement_sync import sync_bank_account

        env = env_ctx.get()
        Company = get_model("Company")
        BankFeedAccount = get_model("BankFeedAccount")
        now = datetime.now(timezone.utc)
        companies = await Company.filter(active=True).all()
        for company in companies:
            # `as_company` sets the selection (so this company's company_scoped mode +
            # credentials load) AND the acting company, so anything the sync resolves
            # per-company — a journal, an account role — resolves for the company being
            # synced rather than for whoever the job happens to run as.
            with as_company(company.id):
                accounts = await BankFeedAccount.filter(
                    Q(company=company)
                    & Q(enabled=True)
                    & Q(journal__isnull=False)
                    & Q(connection__status="Connected")
                ).all()
                for account in accounts:
                    if account.next_sync_after and account.next_sync_after > now:
                        continue
                    # A savepoint per account: a failure part-way through importing must not
                    # leave half a statement behind, nor poison the accounts after it.
                    try:
                        async with savepoint():
                            with elevate():
                                await sync_bank_account(account)
                    except Exception as exc:
                        logger.exception(
                            "%s: bank feed sync failed for account %s",
                            env.db_name,
                            account.id,
                        )
                        # Said on the account, as a failed fetch already is: it used to keep
                        # reading healthy while its statements quietly stopped updating.
                        await BankFeedAccount.filter(id=account.id).update(
                            status="Error",
                            sync_error=str(exc)[:500],
                            next_sync_after=now + timedelta(seconds=await cls._failed_sync_backoff(account)),
                        )

    async def _failed_sync_backoff(cls, account):
        """Seconds before a failed account is tried again: its provider's own pull interval,
        as for a failed fetch (_statement_sync), so a sync that keeps failing does not burn a
        rate-limited provider's daily quota every tick."""
        await account.fetch_related("connection", "connection__integration")
        integration = account.connection.integration if account.connection else None
        return await integration.bank_feed_min_interval() if integration else 6 * 3600

    async def sync_now(self):
        """The Integration form's 'Sync Now' button — pull every connected account for
        this bank-feed provider in the current company right away, ignoring the
        per-account throttle (an explicit user action)."""
        if not await self._is_bank_feed():
            return await super().sync_now()
        from ._statement_sync import sync_bank_account

        BankFeedAccount = get_model("BankFeedAccount")
        accounts = await BankFeedAccount.filter(
            Q(connection__integration=self)
            & Q(enabled=True)
            & Q(journal__isnull=False)
            & Q(connection__status="Connected")
        ).all()
        with elevate():
            for account in accounts:
                await sync_bank_account(account)
        await self.update(last_synced_date=datetime.now(timezone.utc))
