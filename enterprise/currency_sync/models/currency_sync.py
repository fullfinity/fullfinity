# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Daily exchange rates, filed against each company.

The rates themselves belong to `invoicing` -- `CurrencyRate` is a free model and stays one. This
module only fills it in. That separation is deliberate and has a consequence worth knowing: when
a licence lapses the SYNCING stops, but every rate already banked stays readable and every
conversion keeps working. Revaluation, consolidation and multi-currency invoicing all carry on
against the rates on hand. What is licensed is the feed, not the books.

WHY PER COMPANY. `CurrencyRate.rate` means "1 unit of this currency = X units of the COMPANY's
currency", so a group whose companies keep different books needs genuinely different numbers for
the same day. One fetch, then one set of rows per company -- and `Integration.enabled` is
`company_scoped`, so a company that prices by contract can be left out of it entirely.
"""
import hashlib
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

# outbound: reads public exchange rates.
import httpx

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

#: Where the hosted service lives. Overridable per company below -- a self-hoster may run their
#: own copy, and a licensed instance behind an egress proxy has to.
_DEFAULT_SERVICE_URL = "https://rates.fullfinity.com"

#: Seconds allowed for the whole request. The service answers from its own store, so a slow
#: reply means it is unwell; the hourly pass retries, and yesterday's rates keep resolving.
_TIMEOUT_S = 30

#: The ECB publishes on working days around 16:00 CET. Syncing before that just files yesterday
#: again, so the window opens after it and runs six hours wide.
_WINDOW_OPENS_UTC = 15
_WINDOW_HOURS = 6


def _sync_hour(db_name: str) -> int:
    """The hour, in UTC, at which THIS instance syncs.

    Derived from the database name rather than fixed, because a fixed hour is the one thing that
    turns a trivial load into a real one: a hundred thousand instances all asking at 16:00:00 is
    1,700 requests a second, and the same instances spread over the window is fourteen. Costs
    nothing, and it is stable across restarts so an instance keeps its slot.
    """
    digest = hashlib.sha256(db_name.encode()).digest()
    return _WINDOW_OPENS_UTC + (digest[0] % _WINDOW_HOURS)


class CurrencySyncIntegration(Model):
    """Rate syncing, hung off the shared Integration record."""

    __inherit__ = "Integration"

    rate_service_url = Char(
        max_length=255,
        company_scoped=True,
        description="Rate Service URL",
        hint="Leave blank to use Fullfinity's hosted rate service. Point this at your own "
             "instance if you run one.",
    )

    # Per company, deliberately -- `Integration.last_synced_date` is a single value for the whole
    # record, so using it to decide "already done today" would let the first company through and
    # then skip every other one for the rest of the day.
    rate_last_synced = Datetime(
        company_scoped=True,
        description="Rates Last Synced",
        hint="When this company last received exchange rates.",
    )

    @Model.calculate()
    async def calc_supports_test_mode(self):
        """The rate service has no sandbox: one public endpoint (or your own, via Rate Service
        URL). It is filed under Banking, which turns Mode / Sandbox URL on for bank feeds —
        dead controls here, so they are switched back off for this record."""
        await super().calc_supports_test_mode()
        for record in self:
            if record.identifier == "currency_sync":
                record.supports_test_mode = False

    # ── The scheduled job ─────────────────────────────────────────────────────────────────────

    async def sync_exchange_rates(cls):
        """The cron entry. Runs hourly, acts once a day, in this instance's own slot."""
        return await cls._sync_all(respect_window=True)

    async def sync_now(self):
        """The Integrations screen's Sync Now, for THIS integration: the unwindowed pass, and
        its report back to the person who pressed it.

        The shared Sync Now reaches a provider through `cron_sync_method`, which is the
        WINDOWED pass here — the generic integration cron fans out to it every ten minutes,
        and pointed at the unwindowed one that fan-out asked the rate service 144 times a
        day per instance instead of once.
        """
        if self.identifier != "currency_sync":
            return await super().sync_now()
        return await get_model("Integration").sync_exchange_rates_now()

    async def sync_exchange_rates_now(cls):
        """Sync Now, from the Integrations screen. Ignores the window and the day marker.

        A separate method rather than a flag: the button must work when a person presses it, and
        a shared entry point that silently did nothing for five hours out of six would read as
        broken every time it was tried outside the window.
        """
        return await cls._sync_all(respect_window=False)

    async def _sync_all(cls, respect_window: bool):
        """Fetch and file rates for every company that wants them.

        Each company is handled inside `as_company`, and the Integration is RE-READ in there. A
        `company_scoped` value is resolved when the record is fetched, not when the attribute is
        touched, so a record loaded outside the scope carries another company's answer -- which
        would silently sync the wrong set of companies.
        """
        env = env_ctx.get()
        if respect_window and datetime.now(timezone.utc).hour < _sync_hour(env.db_name):
            return None

        Integration = get_model("Integration")
        companies = await get_model("Company").filter(active=True).all()

        considered, synced, skipped, failed, missing = [], [], [], [], set()
        for company in companies:
            with as_company(company.id):
                integration = await Integration.filter(identifier="currency_sync").first()
                if integration is None or not integration.enabled:
                    continue
                # Tracked separately from `synced`: a company can be switched on and still
                # write nothing, because its rates were already current or because nothing
                # could price them. Collapsing the two reported "no company has syncing on"
                # to someone who had just switched it on — the one message guaranteed to
                # send them looking in the wrong place.
                considered.append(company)

                last = integration.rate_last_synced
                if respect_window and last and last.date() >= utc_now().date():  # server-date: the sync slot is a UTC hour, so "already synced" counts UTC days
                    skipped.append(company)
                    continue

                # One company's failure is that company's: the rest still sync, and the one
                # that failed is NOT stamped, so the next hourly pass tries it again. Nothing
                # is written from a reply that did not check out (see _call_service).
                try:
                    async with savepoint():
                        written, unpriced = await cls._sync_one_company(integration, company)
                except UserError as exc:
                    logger.warning("%s: exchange rates not synced for company %s: %s",
                                   env.db_name, company.id, exc)
                    failed.append(str(exc))
                    continue
                missing |= unpriced
                if written:
                    synced.append(company)
                # Stamped even on a zero-row pass: the rates were confirmed current, which is a
                # successful sync. Not stamping it would re-fetch every hour for the rest of the
                # day to be told the same thing.
                await integration.update(
                    rate_last_synced=datetime.now(timezone.utc),
                    last_synced_date=datetime.now(timezone.utc),
                )

        return cls._report(considered, synced, skipped, missing, failed)

    async def _sync_one_company(cls, integration, company):
        """One company's rates for today. Returns (rows written, currencies nothing could price).

        Everything is expressed against THIS company's currency, which is what `CurrencyRate`
        stores -- so the request names that currency as its base and the response is inverted
        once, here, rather than at every read.
        """
        await company.fetch_related("currency")
        if company.currency is None:
            return 0, set()

        wanted = await cls._enabled_currencies(company)
        if not wanted:
            return 0, set()

        payload = await cls._call_service(integration, company.currency.name, sorted(wanted))
        as_of = cls._reply_date(payload, company.currency.name)

        # The service answers "units of X per 1 <company currency>". CurrencyRate wants the
        # reciprocal -- "1 X = N units of company currency" -- so it is inverted exactly once,
        # in Decimal, before it ever reaches a float column. Only a finite, positive quote is
        # a rate: Infinity would invert to a ZERO rate, NaN cannot be compared at all, and
        # either filed would value every document in that currency at nothing.
        rates = {}
        for code, value in (payload.get("rates") or {}).items():
            if code not in wanted or isinstance(value, bool):
                continue
            try:
                quoted = Decimal(str(value))
            except (InvalidOperation, TypeError, ValueError):
                continue
            if quoted.is_finite() and quoted > 0:
                rates[code] = Decimal(1) / quoted

        unpriced = {code for code in wanted if code not in rates}
        written = await cls._file_rates(company, as_of, rates)
        return written, unpriced

    def _reply_date(cls, payload, base_code):
        """The day the reply's rates belong to — once the reply is shown to be the one asked
        for. A reply quoted against another base would be filed against this company's
        currency as if it were, every rate off by that cross rate and nothing to say so."""
        if not isinstance(payload, dict) or payload.get("base") != base_code:
            raise UserError(t("The rate service sent rates in an unexpected form. No rates were changed."))
        try:
            as_of = date.fromisoformat(str(payload.get("date") or ""))
        except ValueError:
            raise UserError(t("The rate service sent rates in an unexpected form. No rates were changed."))
        # The rate service dates its rates by the ECB's publishing day (CET), not by any
        # company's day, so this sanity bound is on that calendar; a day's slack covers every zone.
        if as_of > utc_now().date() + timedelta(days=1):  # server-date: rates carry the ECB's publishing day
            # A day ahead is the date line; anything further is a clock or a bug, and a
            # rate dated in the future would be used by no document until then.
            raise UserError(t("The rate service sent rates in an unexpected form. No rates were changed."))
        return as_of

    async def _enabled_currencies(cls, company):
        """Currency codes worth asking for: the ones switched on, minus the company's own.

        `Currency.active` defaults to False and currencies are enabled one at a time, so this is
        a handful even though 119 ship. Asking for all of them would file rows nobody reads,
        per company, every day.
        """
        Currency = get_model("Currency")
        return {
            currency.name
            for currency in await Currency.filter(active=True).all()
            if currency.id != company.currency_id
        }

    async def _call_service(cls, integration, base_code, symbols):
        """Ask the rate service for today's rates against one company's currency.

        No credential is sent. The service is open -- what it serves is public reference data,
        and it authenticates nobody (see its config.py). Presenting a licence token to it would
        hand a credential to something that has no use for one.
        """
        base_url = (integration.rate_service_url or "").rstrip("/") or _DEFAULT_SERVICE_URL

        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_S, follow_redirects=True) as client:
                response = await client.get(
                    f"{base_url}/v1/rates/latest",
                    params={"base": base_code, "symbols": ",".join(symbols)},
                )
        except httpx.HTTPError as exc:
            logger.warning("rate service %s unreachable: %s", base_url, exc)
            raise UserError(
                t("Couldn't reach the rate service. Rates will be retried on the next "
                  "scheduled sync.")
            )
        if response.status_code == 429:
            # Rate limited: the next scheduled pass retries, and `date__lte` resolution
            # means yesterday's rates keep working meanwhile.
            raise UserError(
                t("The rate service is rate limiting this instance. Rates will be retried "
                  "on the next scheduled sync.")
            )
        if response.status_code >= 400:
            logger.warning("rate service %s answered HTTP %s", base_url, response.status_code)
            raise UserError(
                t("The rate service could not provide rates right now. Rates will be retried "
                  "on the next scheduled sync.")
            )
        try:
            return response.json()
        except ValueError:
            raise UserError(t("The rate service sent rates in an unexpected form. No rates were changed."))

    async def _file_rates(cls, company, as_of, rates):
        """Write one company's rates for one day, updating rather than duplicating.

        `CurrencyRate` is unique on (currency, company, date), so a second run in the same day
        has to find and update the existing row -- re-running the cron must be free, not an
        error. Both sides are done in bulk: two queries, not two per currency.
        """
        if not rates:
            return 0

        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")

        by_code = {c.name: c for c in await Currency.filter(name__in=sorted(rates)).all()}
        existing = {
            row.currency_id: row
            for row in await CurrencyRate.filter(
                Q(company__id=company.id) & Q(date=as_of)
                & Q(currency__id__in=[c.id for c in by_code.values()])
            ).all()
        }

        creates, updates = [], {}
        for code, rate in rates.items():
            currency = by_code.get(code)
            if currency is None:
                continue
            value = float(rate)
            row = existing.get(currency.id)
            if row is None:
                creates.append({"currency": currency.id, "company": company.id,
                                "date": as_of, "rate": value})
            elif row.rate != value:
                updates.setdefault(value, []).append(row)

        if creates:
            await CurrencyRate.create(creates)
        for value, rows in updates.items():
            await CurrencyRate.update(rows, rate=value)
        return len(creates) + sum(len(rows) for rows in updates.values())

    def _report(cls, considered, synced, skipped, missing, failed=()):
        """Say what happened, including when the answer is 'partly'.

        A button whose only outcomes are silence and an exception cannot express a partial run,
        so a sync that covered four companies out of five would report exactly like one that
        covered all five.
        """
        if not considered:
            return {
                "type": "notify", "color": "orange",
                "title": t("No rates synced"),
                "message": t("No company has exchange rate syncing switched on."),
            }

        parts = [t_plural("Updated rates for {count} company.",
                     "Updated rates for {count} companies.", count=len(synced))] if synced else []
        if failed:
            # The reasons repeat per company (one service), so each is said once.
            parts.extend(sorted(set(failed)))
        if considered and not synced and not skipped and not missing and not failed:
            parts.append(t("Rates were already up to date."))
        if skipped:
            parts.append(t("{count} already up to date.", count=len(skipped)))
        if missing:
            parts.append(
                t("No rate available for {currencies}.",
                  currencies=summarize_list(sorted(missing)))
            )
        return {
            "type": "notify",
            "color": "red" if failed and not synced else ("orange" if missing or failed else "green"),
            "title": t("Exchange rates"),
            "message": " ".join(parts),
        }
