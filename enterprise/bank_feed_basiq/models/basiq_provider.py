# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Basiq bank-feed provider.

Extends the shared `Integration` record with Basiq credentials and the bank-feed hooks
(hosted Consent UI connect, filtered `/transactions` pull). Guarded by `_is_basiq()` so
it only acts on the Basiq integration and defers to `super()` otherwise.

Coverage: Australia & New Zealand (CDR open banking). Basiq's auth is two-legged on one
`POST /token` endpoint — a SERVER_ACCESS token for backend calls (cached per key) and a
per-user CLIENT_ACCESS token minted fresh for each hosted-consent session. The wire
protocol lives in `_basiq_api.py`.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

from ._basiq_api import BASIQ_BASE_URL, BasiqClient, BasiqError

_MODULE = "bank_feed_basiq"

# Stable email per company so a re-created Basiq user is idempotent (Basiq keys a user on
# its email). Kept off any real inbox — Basiq never sends to it.
_USER_EMAIL = "company-{company_id}@bankfeed.fullfinity"
# The user→id mapping is a durable-ish handle, but valstore is a cache: refresh a long
# ttl on every read so an active company's mapping never lapses.
_USER_TTL = 30 * 24 * 3600

# The ONE return address entered in the Basiq Dashboard (see routes/callback.py).
_CALLBACK_PATH = "/api/bank_feed/basiq/callback"

# Basiq re-fetches a connection's data only when asked (or when Basiq has switched on its
# smart cache for the application). A connection not refreshed for this long is asked to
# refresh before it is read; the pull after next then sees the new data.
_STALE_AFTER = timedelta(hours=20)

# How long a return waits for the connect job to finish listing the accounts, and how often
# it looks. The Consent UI can hand the user back while the bank is still answering.
_JOB_WAIT_S = 30
_JOB_POLL_S = 2


class BasiqBankFeed(Model):
    _verbose_name = "Basiq Bank Feed"
    __inherit__ = "Integration"

    basiq_api_key = Encrypted(
        description="API Key",
        company_scoped=True,
        hint="Your Basiq API key.",
    )
    # The Consent UI returns to the one Redirect URL set in the Basiq Dashboard; the address
    # is fixed by this module, so it is shown rather than typed.
    basiq_redirect_url = Char(
        description="Redirect URL",
        hint="Enter this address as the Redirect URL in the Basiq Dashboard (Customise UI → "
        "External URLs).",
        calculate="calc_basiq_redirect_url",
        store=False,
    )

    @Model.calculate()
    async def calc_basiq_redirect_url(self):
        base = (await get_app_config("base_url") or "").rstrip("/")
        for record in self:
            record.basiq_redirect_url = f"{base}{_CALLBACK_PATH}"

    async def _is_basiq(self) -> bool:
        await self.fetch_related("module")
        return bool(self.module) and self.module.identifier == _MODULE

    async def _basiq_client(self) -> BasiqClient:
        if not self.basiq_api_key:
            raise UserError(t("Enter your Basiq API key before connecting."))
        # One published host — the API key decides the network. Routed through
        # api_base_url anyway so a sandbox override still reaches this provider.
        return BasiqClient(
            api_key=self.basiq_api_key,
            base_url=await self.api_base_url(BASIQ_BASE_URL, BASIQ_BASE_URL),
        )

    def _basiq_store(self):
        return env_ctx.get().valstore(_MODULE)

    # --- auth ------------------------------------------------------------------

    async def _basiq_server_token(self) -> str:
        """A cached backend (SERVER_ACCESS) token — one per API key, reused across
        workers until just before it expires."""
        client = (await self._basiq_client())
        store = self._basiq_store()
        cache_key = f"server_token:{self.basiq_api_key[-8:]}"
        cached = await store.get(cache_key)
        if cached:
            return cached
        data = await client.token("SERVER_ACCESS")
        token = data.get("access_token")
        if not token:
            raise UserError(t("Basiq did not return an access token — check your API key."))
        expires_in = int(data.get("expires_in") or 3600)
        await store.set(cache_key, token, ttl=max(expires_in - 60, 60))
        return token

    async def _basiq_client_token(self, user_id: str) -> str:
        """A per-user (CLIENT_ACCESS) token for the hosted Consent UI — minted fresh for
        each connect, never cached (it's bound to one user + one short-lived session)."""
        client = (await self._basiq_client())
        data = await client.token("CLIENT_ACCESS", user_id=user_id)
        token = data.get("access_token")
        if not token:
            raise UserError(t("Basiq did not return a client token — please try again."))
        return token

    async def _basiq_ensure_user(self, company_id: int) -> str:
        """The Basiq user id for a company — one Basiq user per company, created on first
        use and cached. Basiq scopes connections/accounts/transactions under a user."""
        store = self._basiq_store()
        # Keyed by API key too: a Basiq user belongs to one application, so a company that
        # moves from its sandbox key to its production key must get a user there.
        cache_key = f"user:{self.basiq_api_key[-8:]}:{company_id}"
        cached = await store.get(cache_key)
        if cached:
            await store.expire(cache_key, _USER_TTL)
            return cached
        client = (await self._basiq_client())
        server_token = await self._basiq_server_token()
        email = _USER_EMAIL.format(company_id=company_id)
        try:
            created = await client.create_user(server_token, email=email)
        except BasiqError as exc:
            raise UserError(
                t("Couldn't set up a Basiq user for this company: {error}", error=exc.reason)
            )
        user_id = created.get("id")
        if not user_id:
            raise UserError(t("Basiq did not return a user id."))
        await store.set(cache_key, user_id, ttl=_USER_TTL)
        return user_id

    # --- capabilities ----------------------------------------------------------

    async def supports_bank_feed(self) -> bool:
        return True if await self._is_basiq() else await super().supports_bank_feed()

    async def bank_feed_requires_institution(self) -> bool:
        # Basiq's hosted Consent UI presents the bank list itself — no up-front pick.
        return False if await self._is_basiq() else await super().bank_feed_requires_institution()

    async def bank_feed_min_interval(self) -> int:
        if not await self._is_basiq():
            return await super().bank_feed_min_interval()
        # Basiq refreshes CDR data a few times a day; a 6-hour floor is comfortably safe.
        return 6 * 3600

    async def enable_integration(self):
        if await self._is_basiq() and not self.basiq_api_key:
            raise UserError(t("Enter your Basiq API key before enabling."))
        await super().enable_integration()

    # --- connect ---------------------------------------------------------------

    async def create_bank_link(self, connection) -> dict:
        if not await self._is_basiq():
            return await super().create_bank_link(connection)
        user_id = await self._basiq_ensure_user(connection.company_id)
        client_token = await self._basiq_client_token(user_id)
        # Stash the Basiq user so finalize/pull/revoke can scope under it.
        connection.provider_data = {"user_id": user_id}
        params = urlencode(
            {"token": client_token, "action": "connect", "state": connection.reference or ""}
        )
        url = f"https://consent.basiq.io/home?{params}"
        return {"url": url}

    async def finalize_bank_link(self, connection, params: dict) -> list:
        if not await self._is_basiq():
            return await super().finalize_bank_link(connection, params)
        user_id = (connection.provider_data or {}).get("user_id")
        if not user_id:
            raise UserError(t("Missing Basiq user — please start the connection again."))
        server_token = await self._basiq_server_token()
        client = (await self._basiq_client())

        # The return names the jobs this consent session ran; each job's source IS the
        # connection it made. Only when it names none is the newest connection taken.
        job_ids = [
            j for j in ",".join(
                filter(None, [params.get("jobIds"), params.get("jobId")])
            ).split(",") if j.strip()
        ]
        chosen = None
        for job_id in job_ids:
            job = await self._basiq_settled_job(client, server_token, job_id.strip())
            connection_id = self._basiq_job_connection(job, user_id)
            if connection_id:
                chosen = (await client.get_connection(server_token, user_id, connection_id)) or {}
                chosen.setdefault("id", connection_id)
        if not chosen:
            connections = await client.get(server_token, f"/users/{user_id}/connections")
            chosen = self._basiq_pick_connection(connections.get("data") or [])
        if not chosen:
            raise UserError(t("Bank connection is still being set up — try again in a moment."))

        connection.external_id = chosen.get("id")
        expiry = chosen.get("expiryDate")
        if expiry:
            connection.consent_expires_at = _parse_dt(expiry)
        # Saved HERE, by the provider that set them: the shared callback then writes only
        # the status, and the token/handle set on this record would otherwise never reach
        # the database — the connection read Connected and every pull failed for want of it.
        await connection.save()

        accounts = await (await self._basiq_client()).get(server_token, f"/users/{user_id}/accounts")
        chosen_id = chosen.get("id")
        result = []
        for acc in accounts.get("data") or []:
            acc_conn = acc.get("connection")
            if acc_conn is not None and acc_conn != chosen_id:
                continue
            result.append(self._basiq_to_account(acc))
        return result

    @staticmethod
    async def _basiq_settled_job(client, server_token, job_id) -> dict:
        """The job once its accounts step has finished (or the wait runs out). Finalizing
        before then lists no accounts, and a connection would be left Connected with
        nothing under it to map."""
        waited = 0
        while True:
            job = await client.get_job(server_token, job_id)
            steps = {s.get("title"): s.get("status") for s in (job.get("steps") or [])}
            accounts_step = steps.get("retrieve-accounts")
            if accounts_step in ("success", "failed") or steps.get("verify-credentials") == "failed":
                return job
            if waited >= _JOB_WAIT_S:
                return job
            await asyncio.sleep(_JOB_POLL_S)
            waited += _JOB_POLL_S

    @staticmethod
    def _basiq_job_connection(job: dict, user_id: str) -> str | None:
        """The connection a job made — only if it is under OUR Basiq user. The job id came
        back through the browser, so a job of another user is ignored, not followed."""
        source = ((job or {}).get("links") or {}).get("source") or ""
        marker = f"/users/{user_id}/connections/"
        if marker not in source:
            return None
        return source.split(marker, 1)[1].split("/")[0].split("?")[0] or None

    @staticmethod
    def _basiq_pick_connection(rows: list) -> dict | None:
        """The newest connection under the user, preferring an active/pending one."""
        if not rows:
            return None
        preferred = [r for r in rows if r.get("status") in ("active", "pending")]
        pool = preferred or rows
        # Rows come newest-last from Basiq; fall back to that ordering if no timestamp.
        return pool[-1]

    @staticmethod
    def _basiq_to_account(a: dict) -> dict:
        balance = a.get("balance")
        cls = a.get("class") or {}
        return {
            "external_id": a.get("id"),
            "name": a.get("name"),
            "account_number": a.get("accountNo"),
            "type": cls.get("type"),
            "currency": a.get("currency"),
            "balance": float(balance) if balance is not None else None,
        }

    # --- pull ------------------------------------------------------------------

    async def fetch_bank_transactions(self, account, *, date_from) -> dict:
        if not await self._is_basiq():
            return await super().fetch_bank_transactions(account, date_from=date_from)
        await account.fetch_related("connection")
        connection = account.connection
        user_id = (connection.provider_data or {}).get("user_id")
        if not user_id:
            raise UserError(t("Basiq connection is missing its user id."))
        server_token = await self._basiq_server_token()
        await self._basiq_keep_fresh(connection, user_id, server_token)

        date_str = (date_from.isoformat() if isinstance(date_from, (date, datetime)) else str(date_from))[:10]
        # Basiq's v3 filter grammar: `<property>.<condition>(<value>)`, comma = AND. The
        # account is `account.id` (there is no `transaction.account`), and `gteq` keeps the
        # first day of the window, which `gt` would drop.
        filter_value = (
            f"account.id.eq('{account.external_id}'),"
            f"transaction.postDate.gteq('{date_str}')"
        )
        path = f"/users/{user_id}/transactions?" + urlencode({"filter": filter_value, "limit": 500})

        transactions = []
        next_url = path
        while next_url:
            try:
                page = await (await self._basiq_client()).get(server_token, next_url)
            except BasiqError as exc:
                # A lapsed/withdrawn consent surfaces as a 403 — flag for reconnect.
                if exc.status_code == 403:
                    await connection.update(status="Reauth Required", error_message=exc.reason)
                raise
            for txn in page.get("data") or []:
                transactions.append(self._basiq_to_txn(txn))
            links = page.get("links") or {}
            next_url = links.get("next")

        return {
            "transactions": transactions,
            "cursor": None,
            "balance": None,
            "balance_currency": None,
        }

    async def _basiq_keep_fresh(self, connection, user_id, server_token):
        """Read the connection's own state before its transactions: an `invalid` one needs
        the user back at their bank, and one not refreshed lately is asked to refresh —
        without that, Basiq keeps answering with the data of the day it was connected."""
        if not connection.external_id:
            return
        client = (await self._basiq_client())
        try:
            row = await client.get_connection(server_token, user_id, connection.external_id)
        except BasiqError as exc:
            if exc.status_code in (403, 404):
                await connection.update(status="Reauth Required", error_message=exc.reason)
                raise
            return
        if (row or {}).get("status") == "invalid":
            message = t("The bank connection needs to be reauthorised. Reconnect it to resume syncing.")
            await connection.update(status="Reauth Required", error_message=message)
            raise UserError(message)
        last_used = _parse_dt((row or {}).get("lastUsed") or "")
        if last_used is None or datetime.now(timezone.utc) - last_used > _STALE_AFTER:
            try:
                await client.refresh_connection(server_token, user_id, connection.external_id)
            except BasiqError:
                # Best effort: the data already held is still worth reading.
                pass

    @staticmethod
    def _basiq_to_txn(txn: dict) -> dict:
        # Basiq `amount` is a signed STRING — negative = debit (out), positive = credit
        # (in), matching the statement-line convention already. Do NOT negate, and do NOT
        # re-apply the `direction` field.
        raw = txn.get("amount")
        amount = float(raw) if raw is not None else None
        post = txn.get("postDate")
        txn_date = None
        if post:
            parsed = _parse_dt(post)
            txn_date = parsed.date() if parsed else None
        txn_id = txn.get("id")
        return {
            "external_id": txn_id,
            "date": txn_date,
            "amount": amount,
            "currency": txn.get("currency"),
            "description": txn.get("description"),
            "reference": str(txn_id) if txn_id is not None else None,
            "pending": txn.get("status") == "pending",
        }

    async def revoke_bank_link(self, connection) -> None:
        if not await self._is_basiq():
            return await super().revoke_bank_link(connection)
        user_id = (connection.provider_data or {}).get("user_id")
        if not (user_id and connection.external_id):
            return
        server_token = await self._basiq_server_token()
        await (await self._basiq_client()).delete_connection(server_token, user_id, connection.external_id)


def _parse_dt(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp (Basiq emits e.g. `2026-07-16T00:00:00Z`)."""
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.fromisoformat(text[:10]).replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed
