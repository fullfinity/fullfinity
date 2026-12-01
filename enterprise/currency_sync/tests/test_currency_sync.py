# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Tests for exchange rate syncing.

Network-free: the rate service call is patched, so these assert what this module is actually
responsible for -- inverting the quote into what `CurrencyRate` stores, filing one set of rows
per company, being safe to re-run, and spreading its own schedule.

Run with:
    ./fullfinity-server -c config.yaml test --module currency_sync
"""
from datetime import date, datetime, timezone
from unittest.mock import patch

from fullfinity.engine.base import get_model, Q, as_company
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.currency_sync.models.currency_sync import _sync_hour


class CurrencySyncTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Integration = get_model("Integration")

        # Currencies ship INACTIVE and every model read carries an implicit `active=True`, so a
        # plain filter finds none of them. Naming both values is what opts the query out of it --
        # the same reason `Company.currency` declares `Q(active__in=[True, False])`.
        async def _currency(code):
            return await Currency.filter(Q(name=code) & Q(active__in=[True, False])).first()

        cls.usd = await _currency("USD")
        cls.eur = await _currency("EUR")
        cls.aed = await _currency("AED")
        for currency in (cls.usd, cls.eur, cls.aed):
            await currency.update(active=True)

        cls.company = await Company.filter().first()
        await cls.company.update(currency=cls.usd.id)

        # Deliberately NOT cached on the class: `enabled` is company_scoped, and a record read
        # outside a company scope carries the wrong answer. Every test re-reads it in scope.
        assert await Integration.filter(identifier="currency_sync").first() is not None

    async def setUp(self):
        """Syncing is ON only for this class's company -- for the duration of each test.

        Installing the module switches syncing on for every company that exists at that moment
        (see `post_install`), so what else is switched on depends on what installed first: a
        demo company created before this module is enabled, one created after is not. Every
        report asserted here describes the whole pass, so another company in it -- one synced
        against the real hosted service, or failing on a quote in another base -- changes the
        answer. Switched off inside the test's savepoint, so it is undone with the test.
        """
        Integration = get_model("Integration")
        for company in await get_model("Company").filter(active=True).all():
            if company.id == self.company.id:
                continue
            with as_company(company.id):
                integration = await Integration.filter(identifier="currency_sync").first()
                if integration.enabled:
                    await integration.update(enabled=False)

    def _service_reply(self, rates, day=None):
        """A reply shaped like the service's: units of each symbol per 1 company currency."""
        return {"base": "USD", "date": (day or date.today()).isoformat(), "rates": rates}


class TestRateFiling(CurrencySyncTestBase):
    async def test_quote_is_inverted_into_what_currency_rate_stores(self):
        """The service answers "units of X per 1 company currency"; CurrencyRate stores the
        reciprocal. Getting this backwards is invisible until a foreign invoice is off by the
        square of the rate."""
        Integration = get_model("Integration")
        CurrencyRate = get_model("CurrencyRate")

        with as_company(self.company.id):
            integration = await Integration.filter(identifier="currency_sync").first()
            await integration.update(enabled=True)
            with patch.object(Integration, "_call_service",
                              return_value=self._service_reply({"AED": 3.6725})):
                await Integration.sync_exchange_rates_now()

        row = await CurrencyRate.filter(
            Q(currency__id=self.aed.id) & Q(company__id=self.company.id)
        ).order_by("date DESC").first()
        self.assertIsNotNone(row, "no rate was filed")
        # 1 AED = 1/3.6725 USD
        self.assertAlmostEqual(row.rate, 1 / 3.6725, places=8)

    async def test_rerunning_updates_rather_than_duplicating(self):
        """CurrencyRate is unique on (currency, company, date). Re-running the cron -- which
        happens whenever a pass is retried -- must be free, not a constraint violation."""
        Integration = get_model("Integration")
        CurrencyRate = get_model("CurrencyRate")

        with as_company(self.company.id):
            integration = await Integration.filter(identifier="currency_sync").first()
            await integration.update(enabled=True)
            for quote in (3.6725, 3.7):
                with patch.object(Integration, "_call_service",
                                  return_value=self._service_reply({"AED": quote})):
                    await Integration.sync_exchange_rates_now()

        rows = await CurrencyRate.filter(
            Q(currency__id=self.aed.id) & Q(company__id=self.company.id) & Q(date=date.today())
        ).all()
        self.assertEqual(len(rows), 1, "a second pass duplicated the row")
        self.assertAlmostEqual(rows[0].rate, 1 / 3.7, places=8)

    async def test_a_company_with_syncing_off_is_left_alone(self):
        """`Integration.enabled` is company_scoped, and a company pricing by contract must not
        have rates filed under it by a job acting for another company."""
        Integration = get_model("Integration")
        CurrencyRate = get_model("CurrencyRate")

        with as_company(self.company.id):
            integration = await Integration.filter(identifier="currency_sync").first()
            await integration.update(enabled=False)
        before = await CurrencyRate.filter(Q(company__id=self.company.id)).count()

        with patch.object(Integration, "_call_service",
                          return_value=self._service_reply({"AED": 3.6725})):
            await Integration.sync_exchange_rates_now()

        after = await CurrencyRate.filter(Q(company__id=self.company.id)).count()
        self.assertEqual(before, after, "rates were filed for a company that had syncing off")

    async def test_the_company_currency_is_never_requested(self):
        """Asking for the base against itself is meaningless, and filing a 1.0 row for the
        company's own currency would put a redundant record in front of every user."""
        Integration = get_model("Integration")
        with as_company(self.company.id):
            wanted = await Integration._enabled_currencies(self.company)
        self.assertNotIn("USD", wanted)
        self.assertIn("AED", wanted)


class TestScheduleSpread(CurrencySyncTestBase):
    async def test_instances_are_spread_across_the_window(self):
        """The one decision that determines whether this scales. A fixed hour means every
        instance asks at the same instant; a hash of the database name means they do not."""
        hours = {_sync_hour(f"tenant_{n}") for n in range(400)}
        self.assertGreater(len(hours), 1, "every instance would sync in the same hour")
        self.assertTrue(all(15 <= hour < 21 for hour in hours), f"hours out of window: {hours}")

    async def test_an_instance_keeps_its_slot(self):
        """Stable across restarts, or an instance would drift and could sync twice in a day."""
        self.assertEqual(_sync_hour("tenant_a"), _sync_hour("tenant_a"))


class TestMissingRateIsReported(CurrencySyncTestBase):
    async def test_a_currency_the_service_cannot_price_is_named(self):
        """A currency nothing can price -- a redenominated one, say -- must be reported rather
        than silently absent, since the alternative is a user finding out from a blocked
        invoice weeks later."""
        Integration = get_model("Integration")
        with as_company(self.company.id):
            integration = await Integration.filter(identifier="currency_sync").first()
            await integration.update(enabled=True)
            with patch.object(Integration, "_call_service",
                              return_value=self._service_reply({})):
                result = await Integration.sync_exchange_rates_now()

        self.assertEqual(result["type"], "notify")
        self.assertIn("AED", result["message"])
        self.assertEqual(result["color"], "orange")


class TestInstallHooks(CurrencySyncTestBase):
    async def test_installing_switches_every_company_on(self):
        """Installing it IS the request: left off, the feature would be installed, visible,
        and doing nothing until someone found the switch."""
        from fullfinity.enterprise.currency_sync import post_install

        Integration = get_model("Integration")
        with as_company(self.company.id):
            integration = await Integration.filter(identifier="currency_sync").first()
            await integration.update(enabled=False)
        with patch.object(Integration, "_call_service",
                          return_value=self._service_reply({"AED": 3.6725})):
            await post_install()
        with as_company(self.company.id):
            integration = await Integration.filter(identifier="currency_sync").first()
            self.assertTrue(integration.enabled)

    async def test_an_update_leaves_a_company_that_switched_it_off_alone(self):
        """By the time of an update, "off" is that company's answer -- one pricing by
        contract. The update hook used to switch every company back on, so each upgrade
        quietly resumed filing rates under a company that had said no."""
        from fullfinity.enterprise.currency_sync import post_update

        Integration = get_model("Integration")
        CurrencyRate = get_model("CurrencyRate")
        with as_company(self.company.id):
            integration = await Integration.filter(identifier="currency_sync").first()
            await integration.update(enabled=False)
        before = await CurrencyRate.filter(Q(company__id=self.company.id)).count()
        with patch.object(Integration, "_call_service",
                          return_value=self._service_reply({"AED": 3.6725})):
            await post_update()
        with as_company(self.company.id):
            integration = await Integration.filter(identifier="currency_sync").first()
            self.assertFalse(integration.enabled, "an update switched syncing back on")
        after = await CurrencyRate.filter(Q(company__id=self.company.id)).count()
        self.assertEqual(before, after, "an update filed rates for a company that had syncing off")


class _RateServiceStub:
    """A real HTTP rate service on an ephemeral port, answering every request with one fixed
    status and body — so the module's own request, timeout and error handling run, not a
    patched stand-in for them."""

    def __init__(self, status, body):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        payload = body if isinstance(body, bytes) else json.dumps(body).encode()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TestAFailedFetchWritesNothing(CurrencySyncTestBase):
    """A rate is what every foreign document is valued at. A fetch that failed, or answered
    something that is not a rate, must leave the rates on hand exactly as they were — and say
    so — never file a zero, a garbage number, or another base's quote."""

    async def _sync_against(self, status, body):
        Integration = get_model("Integration")
        CurrencyRate = get_model("CurrencyRate")
        stub = _RateServiceStub(status, body)
        try:
            with as_company(self.company.id):
                integration = await Integration.filter(identifier="currency_sync").first()
                await integration.update(enabled=True, rate_service_url=stub.url)
                before = await CurrencyRate.filter(Q(company__id=self.company.id)).count()
                result = await Integration.sync_exchange_rates_now()
                after = await CurrencyRate.filter(Q(company__id=self.company.id)).count()
                await integration.update(rate_service_url=None)
        finally:
            stub.close()
        return result, after - before

    async def test_a_service_error_writes_nothing_and_is_reported(self):
        result, written = await self._sync_against(503, {"detail": "upstream down"})
        self.assertEqual(written, 0)
        self.assertEqual(result["color"], "red")
        self.assertIn("rate service", result["message"])
        self.assertNotIn("503", result["message"])

    async def test_a_body_that_is_not_json_writes_nothing(self):
        result, written = await self._sync_against(200, b"<html>maintenance</html>")
        self.assertEqual(written, 0)
        self.assertEqual(result["color"], "red")

    async def test_a_reply_in_another_base_writes_nothing(self):
        result, written = await self._sync_against(
            200, {"base": "EUR", "date": date.today().isoformat(), "rates": {"AED": 4.0}})
        self.assertEqual(written, 0)
        self.assertEqual(result["color"], "red")

    async def test_non_rates_are_never_filed(self):
        """Infinity would invert to a ZERO rate; zero, negatives and text are not rates."""
        result, written = await self._sync_against(
            200, {"base": "USD", "date": date.today().isoformat(),
                  "rates": {"AED": "Infinity", "EUR": 0}})
        self.assertEqual(written, 0)
        self.assertIn("AED", result["message"])

    async def test_an_unreachable_service_writes_nothing(self):
        stub = _RateServiceStub(200, {})
        dead_url = stub.url
        stub.close()
        Integration = get_model("Integration")
        with as_company(self.company.id):
            integration = await Integration.filter(identifier="currency_sync").first()
            await integration.update(enabled=True, rate_service_url=dead_url)
            result = await Integration.sync_exchange_rates_now()
            await integration.update(rate_service_url=None)
        self.assertEqual(result["color"], "red")
        self.assertIn("Couldn't reach the rate service", result["message"])


class TestScheduling(CurrencySyncTestBase):
    async def test_the_shared_integration_cron_calls_the_windowed_pass(self):
        """The generic integration cron fans out every ten minutes through
        `cron_sync_method`. Pointed at the unwindowed pass it asked the rate service 144 times
        a day per instance; the windowed one acts once a day."""
        Integration = get_model("Integration")
        integration = await Integration.filter(identifier="currency_sync").first()
        self.assertEqual(integration.cron_sync_method, "sync_exchange_rates")

    async def test_sync_now_runs_now_and_reports(self):
        Integration = get_model("Integration")
        with as_company(self.company.id):
            integration = await Integration.filter(identifier="currency_sync").first()
            await integration.update(enabled=True)
            with patch.object(Integration, "_call_service",
                              return_value=self._service_reply({"AED": 3.6725})):
                result = await integration.sync_now()
        # The report reaches the person who pressed the button (the shared Sync Now
        # returned nothing at all).
        self.assertEqual(result["type"], "notify")
        self.assertIn("Updated rates for 1 company.", result["message"])



class TestNoTestMode(CurrencySyncTestBase):
    """Rate sync is filed under Banking, which turns Mode / Sandbox URL on for bank feeds —
    but the rate service has no sandbox, so those would be dead controls here."""

    async def test_it_offers_no_test_mode(self):
        integration = await get_model("Integration").filter(identifier="currency_sync").first()
        self.assertFalse(integration.supports_test_mode)
