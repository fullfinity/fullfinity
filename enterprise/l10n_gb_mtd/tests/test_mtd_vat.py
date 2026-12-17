# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""MTD VAT against HMRC's published API: a mocked HMRC answering with the shapes and codes of
the VAT (MTD) API 1.0 specification, and a stubbed sign-in broker.

- the periods are HMRC's obligations, fetched once each;
- the Tax Return screen offers a UK company HMRC's periods, says where each stands and files
  from there;
- a return is calculated from the books (the UK VAT100 boxes), sent with HMRC's field names,
  pence in Boxes 1-5 and whole pounds in Boxes 6-9, `finalised` only after the declaration;
- HMRC's receipt is kept and the return is then frozen;
- figures that changed after calculation are recalculated, never filed unreviewed;
- a duplicate is recorded as filed elsewhere; an expired token is refreshed through the broker,
  and an ended grant asks the user to connect again;
- the scheduled renewal keeps hours of access in hand, survives an unreachable broker, and
  disconnects a company whose grant has ended;
- the fraud-prevention headers follow HMRC's WEB_APP_VIA_SERVER format.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_gb_mtd
"""

import json
import time
import uuid
from datetime import date, timedelta
from unittest import mock

import httpx

from fullfinity.engine.base import UserError, as_company, company_today, elevate, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.enterprise.l10n_gb_mtd.models import _broker, _fraud, _hmrc_api, hmrc_integration

START, END = date(2026, 7, 1), date(2026, 9, 30)


class FakeHmrc:
    """HMRC's VAT API, as its specification describes it."""

    def __init__(self):
        self.requests = []
        self.submit_status = 201

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/obligations"):
            if request.url.params.get("status") == "O":
                return httpx.Response(200, json={"obligations": [
                    {"start": START.isoformat(), "end": END.isoformat(), "due": "2026-11-07", "status": "O",
                     "periodKey": "26C3"}]})
            return httpx.Response(200, json={"obligations": [
                {"start": "2026-04-01", "end": "2026-06-30", "due": "2026-08-07", "status": "F",
                 "periodKey": "26C2", "received": "2026-08-01"},
                {"start": START.isoformat(), "end": END.isoformat(), "due": "2026-11-07", "status": "O",
                 "periodKey": "26C3"}]})
        if path.endswith("/returns") and request.method == "POST":
            if self.submit_status == 403:
                # HMRC's real shape: a business-rule refusal, the reason in the list beneath.
                return httpx.Response(403, json={"code": "BUSINESS_ERROR", "message": "Business validation error",
                                                 "errors": [{"code": "DUPLICATE_SUBMISSION", "path": "/periodKey",
                                                             "message": "The VAT return was already submitted for the given period."}]})
            return httpx.Response(201, headers={"Receipt-ID": "f3d1a5c2-0000-4000-8000-000000000001",
                                                "X-CorrelationId": "c0ffee00-0000-4000-8000-000000000002"},
                                  json={"processingDate": "2026-11-23T10:00:00.000Z", "formBundleNumber": "123456789012",
                                        "paymentIndicator": "BANK", "chargeRefNumber": "XM002610011594"})
        if path.endswith("/liabilities"):
            return httpx.Response(200, json={"liabilities": [
                {"taxPeriod": {"from": START.isoformat(), "to": END.isoformat()}, "type": "VAT Return Debit Charge",
                 "originalAmount": 50.0, "outstandingAmount": 50.0, "due": "2026-11-07"}]})
        return httpx.Response(404, json={"code": "MATCHING_RESOURCE_NOT_FOUND", "message": "Not found"})


class MtdVatTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.hmrc = FakeHmrc()
        real_client = httpx.AsyncClient
        transport = httpx.MockTransport(self.hmrc)
        self._patches = [
            mock.patch.object(_hmrc_api.httpx, "AsyncClient",
                              lambda **kw: real_client(**{**kw, "transport": transport})),
            mock.patch.object(hmrc_integration, "licence_reference", mock.AsyncMock(return_value="licence-hash")),
        ]
        for patch in self._patches:
            patch.start()
        Country = get_model("Country")
        self.uk = await Country.filter(code="GBR").first()
        self.gbp = await get_model("Currency").filter(name="GBP").include_archived().first()
        self.company = (await get_model("Company").create(
            name=f"London Trading Ltd {uuid.uuid4().hex[:4]}", currency=self.gbp.id, country=self.uk.id,
            tax_number="GB 123 4567 89",
        ))[0]
        with elevate():
            await get_model("Configuration").adopt_localization(
                await get_model("Module").filter(identifier="l10n_gb").first(), self.company.id)
        with as_company(self.company.id):
            integration = await get_model("Integration").hmrc()
            await integration.update(hmrc_access_token="access-1", hmrc_refresh_token="refresh-1",
                                     hmrc_token_expires=int(time.time()) + 3600)
        self.taxes = {t.identifier: t for t in await get_model("Tax").filter(identifier__startswith="uk_").all()}

    async def tearDown(self):
        for patch in self._patches:
            patch.stop()
        await super().tearDown()

    async def _sell(self, amount, on=date(2026, 8, 15)):
        product = (await get_model("Product").create(
            name=f"Item {uuid.uuid4().hex[:4]}", sale_taxes=[["link", [self.taxes["uk_vat_20"].id]]],
        ))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        customer = (await get_model("Contact").create(name="Customer", country=self.uk.id, is_customer=True))[0]
        Document = get_model("FinancialDocument")
        journal = await get_model("Journal").resolve_default(self.company.id, "Sale")
        with as_company(self.company.id):
            document = (await Document.create(
                type="Customer Invoice", contact=customer.id, company=self.company.id, journal=journal.id,
                currency=self.gbp.id, date=on, due_date=on + timedelta(days=30),
            ))[0]
            await document.update(lines=[["create", {"description": "Item", "quantity": 1.0, "unit_price": amount,
                                                      "product": variant.id}]])
            await (await Document.filter(id=document.id).first()).post()

    async def _period(self):
        Return = get_model("MtdVatReturn")
        with as_company(self.company.id):
            await Return.action_fetch_periods()
            return await Return.filter(company=self.company.id, period_key="26C3").first()

    async def test_periods_are_hmrcs_obligations(self):
        period = await self._period()
        self.assertEqual((period.period_start, period.period_end, period.state), (START, END, "Open"))
        Return = get_model("MtdVatReturn")
        filed = await Return.filter(company=self.company.id, period_key="26C2").first()
        self.assertEqual(filed.state, "Filed Elsewhere")
        with as_company(self.company.id):
            await Return.action_fetch_periods()
        self.assertEqual(await Return.filter(company=self.company.id).count(), 2)
        self.assertEqual(self.hmrc.requests[0].url.path, "/organisations/vat/123456789/obligations")

    async def _wizard(self, period):
        """The declaration, opened on `period` as the Tax Return screen's Submit to HMRC does."""
        Wizard = get_model("MtdSubmitWizard")
        opened = await period.action_open_submit()
        self.assertEqual(opened["model"], "MtdSubmitWizard")
        return await Wizard.new(await Wizard._default_get(opened["ctx"]))

    async def _report(self, date_from, date_to):
        report = await get_model("FinancialReportData").new({
            "report_type": "Tax Return", "date_from": date_from, "date_to": date_to, "company": self.company.id,
        })
        return await report.action_get_data()

    async def test_the_tax_return_screen_offers_hmrcs_periods_and_filing(self):
        await self._sell(1000.40)
        await self._period()
        with as_company(self.company.id):
            data = await self._report(START, END)
        self.assertEqual([(p["date_from"], p["status"]) for p in data["periods"]],
                         [("2026-07-01", "Open"), ("2026-04-01", "Filed Elsewhere")])
        self.assertEqual(data["notice"]["title"], "Open at HMRC")
        # It opens on the next return to file, not the year to date.
        self.assertEqual(data["default_period"], {"date_from": "2026-07-01", "date_to": "2026-09-30"})
        self.assertEqual([a["method"] for a in data["actions"]], ["action_fetch_periods", "action_open_submit"])
        with as_company(self.company.id):
            elsewhere = await self._report(date(2026, 4, 1), date(2026, 6, 30))
        self.assertEqual(elsewhere["notice"]["title"], "Filed outside Fullfinity")

    async def test_another_countrys_company_keeps_its_own_tax_return(self):
        """A UK and a German company in one database: only the UK one's return files with HMRC."""
        await self._period()
        germany = await get_model("Country").filter(code="DEU").first()
        eur = await get_model("Currency").filter(name="EUR").include_archived().first()
        berlin = (await get_model("Company").create(name=f"Berlin GmbH {uuid.uuid4().hex[:4]}",
                                                    country=germany.id, currency=eur.id))[0]
        with as_company(berlin.id):
            report = await get_model("FinancialReportData").new({
                "report_type": "Tax Return", "date_from": START, "date_to": END, "company": berlin.id,
            })
            data = await report.action_get_data()
        self.assertFalse({"actions", "notice"} & set(data))           # nothing of HMRC's
        self.assertTrue(data["periods"])                               # its own return periods
        self.assertEqual(await get_model("MtdVatReturn").filter(company=berlin.id).count(), 0)

    async def test_a_return_is_declared_submitted_and_kept(self):
        await self._sell(1000.40)
        period = await self._period()
        with as_company(self.company.id):
            wizard = await self._wizard(period)
            self.assertEqual((wizard.box_1, wizard.box_3, wizard.box_5, wizard.box_6, wizard.net_direction),
                             (200.08, 200.08, 200.08, 1000.0, "To Pay"))
            with self.assertRaises(UserError):            # not declared
                await wizard.action_submit()
            wizard.declaration = True
            answer = await wizard.action_submit()
        self.assertEqual(answer["type"], "close")

        sent = json.loads(self.hmrc.requests[-1].content)
        self.assertEqual(sent, {
            "periodKey": "26C3", "finalised": True, "vatDueSales": 200.08, "vatDueAcquisitions": 0.0,
            "totalVatDue": 200.08, "vatReclaimedCurrPeriod": 0.0, "netVatDue": 200.08,
            "totalValueSalesExVAT": 1000, "totalValuePurchasesExVAT": 0, "totalValueGoodsSuppliedExVAT": 0,
            "totalAcquisitionsExVAT": 0,
        })
        headers = self.hmrc.requests[-1].headers
        self.assertEqual(headers["Accept"], "application/vnd.hmrc.1.0+json")
        self.assertEqual(headers["Authorization"], "Bearer access-1")
        self.assertEqual(headers["Gov-Client-Connection-Method"], "WEB_APP_VIA_SERVER")

        period = await get_model("MtdVatReturn").filter(id=period.id).first()
        self.assertEqual(
            (period.state, period.box_1, period.form_bundle_number, period.charge_reference, period.receipt_id),
            ("Submitted", 200.08, "123456789012", "XM002610011594", "f3d1a5c2-0000-4000-8000-000000000001"),
        )
        with self.assertRaises(UserError):
            await period.update(box_1=0.0)
        with as_company(self.company.id):
            owed = await period.action_check_liability()
            data = await self._report(START, END)
        self.assertEqual((await get_model("MtdVatReturn").filter(id=period.id).first()).outstanding_amount, 50.0)
        self.assertEqual(owed["color"], "orange")                 # says what HMRC answered
        self.assertIn("50.00", owed["message"])
        self.assertEqual((data["notice"]["title"], data["notice"]["color"]), ("Filed with HMRC", "green"))
        self.assertEqual([a["method"] for a in data["actions"]], ["action_fetch_periods", "action_check_liability"])

        with as_company(self.company.id):
            await self._sell(100.0, on=date(2026, 9, 1))   # posted into a filed period afterwards
            data = await self._report(START, END)
        self.assertEqual(data["notice"]["color"], "orange")

    async def test_amounts_owed_before_hmrcs_records_begin_are_not_asked_for(self):
        """HMRC answers nothing about a liability ending before December 2017, so the button says
        that instead of asking HMRC and reporting nothing."""
        with as_company(self.company.id):
            old = (await get_model("MtdVatReturn").create(
                company=self.company.id, period_key="17A2", period_start=date(2017, 4, 1),
                period_end=date(2017, 6, 30), state="Submitted"))[0]
            calls = len(self.hmrc.requests)
            result = await old.action_check_liability()
        self.assertEqual(len(self.hmrc.requests), calls)          # HMRC was not asked
        self.assertEqual(result["color"], "blue")
        self.assertIn("December 2017", result["message"])

    async def test_a_period_has_ended_on_the_companys_own_day(self):
        """A period can be filed once the COMPANY's day is past its last day — not the server's.
        The company's clock is moved a day on; the server's is not, so a server-date check still
        says the period is under way."""
        with as_company(self.company.id):
            today = await company_today(self.company.id)
            period = (await get_model("MtdVatReturn").create(
                company=self.company.id, period_key="26Z1", period_start=today - timedelta(days=90),
                period_end=today, state="Open"))[0]
            with self.assertRaises(UserError):
                await period.action_open_submit()
            with self.move_clock(days=1):
                opened = await period.action_open_submit()
        self.assertEqual(opened["model"], "MtdSubmitWizard")

    async def test_a_return_hmrc_holds_is_frozen_for_its_users(self):
        """The `filed` freeze, run as a real invoicing admin, the role that files returns (the
        harness's ambient elevate() bypasses it): a submitted return's fields cannot be changed
        and the return cannot be deleted — yet checking what is owed, which writes HMRC's answer
        onto it, still works."""
        Return = get_model("MtdVatReturn")
        with as_company(self.company.id):
            period = (await Return.create(
                company=self.company.id, period_key="26C9", period_start=START, period_end=END,
                due_date=date(2026, 11, 7), state="Submitted"))[0]
        async with self.act_as_role("invoicing_admin"):
            type(self).env.active_company_ids = frozenset({self.company.id})
            with self.assertRaises(UserError):
                await Return.update([period], due_date=date(2026, 12, 7))
            with self.assertRaises(UserError):
                await Return.delete([period])
        # Asking HMRC reads (and may renew) the company's HMRC connection. The filer is not an
        # administrator and must not need to be: the connection is read on the company's behalf.
        async with self.act_as_role("invoicing_admin"):
            type(self).env.active_company_ids = frozenset({self.company.id})
            with as_company(self.company.id):
                period = await Return.filter(id=period.id).first()
                owed = await period.action_check_liability()
        self.assertEqual(owed["color"], "orange")
        period = await Return.filter(id=period.id).first()
        self.assertEqual((period.due_date, period.outstanding_amount), (date(2026, 11, 7), 50.0))
        self.assertIsNotNone(period.liability_checked_at)

    async def test_figures_that_changed_while_declaring_are_not_filed(self):
        await self._sell(500.0)
        period = await self._period()
        with as_company(self.company.id):
            wizard = await self._wizard(period)
            await self._sell(100.0)
            wizard.declaration = True
            with self.assertRaises(UserError):
                await wizard.action_submit()
        self.assertEqual((await get_model("MtdVatReturn").filter(id=period.id).first()).state, "Open")
        self.assertFalse(any(r.method == "POST" for r in self.hmrc.requests))

    async def test_a_duplicate_is_recorded_as_filed_elsewhere(self):
        self.hmrc.submit_status = 403
        period = await self._period()
        with as_company(self.company.id):
            wizard = await self._wizard(period)
            wizard.declaration = True
            result = await wizard.action_submit()      # an outcome, not an error that rolls back
        self.assertEqual(result["color"], "orange")
        self.assertEqual((await get_model("MtdVatReturn").filter(id=period.id).first()).state, "Filed Elsewhere")

    async def test_an_expired_token_is_refreshed_through_the_broker(self):
        with as_company(self.company.id):
            integration = await get_model("Integration").hmrc()
            await integration.update(hmrc_token_expires=int(time.time()) - 10)
            renewed = {"access_token": "access-2", "refresh_token": "refresh-2", "expires_in": 14400}
            with mock.patch.object(_broker, "refresh", mock.AsyncMock(return_value=renewed)) as refresh:
                token = await (await get_model("Integration").hmrc())._hmrc_access_token()
            refresh.assert_awaited_once_with("sandbox", "refresh-1")
            self.assertEqual(token, "access-2")
            stored = await get_model("Integration").hmrc()
            self.assertEqual(stored.hmrc_refresh_token, "refresh-2")

            await stored.update(hmrc_token_expires=0)
            ended = _broker.BrokerError("grant ended", error="invalid_grant", status_code=400)
            with mock.patch.object(_broker, "refresh", mock.AsyncMock(side_effect=ended)):
                with self.assertRaises(UserError):
                    await (await get_model("Integration").hmrc())._hmrc_access_token()
            self.assertFalse((await get_model("Integration").hmrc()).hmrc_connected)

    async def test_access_is_renewed_ahead_on_schedule(self):
        Integration = get_model("Integration")

        async def stored(*fields):
            # Read INSIDE the block: a company-scoped field answers for the company in force
            # when it is read, so reading the record after the block returned reads the
            # default company's tokens, not this company's.
            with as_company(self.company.id):
                record = await Integration.hmrc()
                values = tuple(getattr(record, name) for name in fields)
            return values[0] if len(values) == 1 else values

        renewed = {"access_token": "access-2", "refresh_token": "refresh-2", "expires_in": 14400}
        with mock.patch.object(_broker, "refresh", mock.AsyncMock(return_value=renewed)) as refresh:
            await Integration.cron_renew_hmrc_access()          # one hour left: renewed
            await self.run_jobs()
            refresh.assert_awaited_once_with("sandbox", "refresh-1")
            await Integration.cron_renew_hmrc_access()          # four hours left: left alone
            await self.run_jobs()
            refresh.assert_awaited_once()
        self.assertEqual(await stored("hmrc_access_token"), "access-2")

        with as_company(self.company.id):
            await (await Integration.hmrc()).update(hmrc_token_expires=int(time.time()) + 600)
        down = _broker.BrokerError("fullfinity.com could not be reached")
        with mock.patch.object(_broker, "refresh", mock.AsyncMock(side_effect=down)) as refresh:
            await Integration.cron_renew_hmrc_access()          # hub down: nothing lost, no raise
            await self.run_jobs()
            refresh.assert_awaited_once()
        self.assertEqual(await stored("hmrc_access_token", "hmrc_refresh_token"),
                         ("access-2", "refresh-2"))

        ended = _broker.BrokerError("grant ended", error="invalid_grant", status_code=400)
        with mock.patch.object(_broker, "refresh", mock.AsyncMock(side_effect=ended)) as refresh:
            await Integration.cron_renew_hmrc_access()
            await self.run_jobs()
            refresh.assert_awaited_once()
        self.assertFalse(await stored("hmrc_connected"))       # the Tax Return now says so

    async def test_a_sign_in_return_must_echo_the_companys_nonce(self):
        with as_company(self.company.id):
            integration = await get_model("Integration").hmrc()
            await integration.update(hmrc_connect_nonce="the-nonce")
            with self.assertRaises(UserError):
                await integration.finish_hmrc_connect("another", "handoff-1")
            tokens = {"access_token": "a", "refresh_token": "r", "expires_in": 14400}
            await integration.update(hmrc_connect_nonce="the-nonce")
            with mock.patch.object(_broker, "redeem", mock.AsyncMock(return_value=tokens)) as redeem:
                await (await get_model("Integration").hmrc()).finish_hmrc_connect("the-nonce", "handoff-1")
            redeem.assert_awaited_once_with("handoff-1")
            stored = await get_model("Integration").hmrc()
            self.assertEqual(stored.hmrc_refresh_token, "r")
            self.assertFalse(stored.hmrc_connect_nonce)
            with self.assertRaises(UserError):              # burnt: a replay is refused
                await stored.finish_hmrc_connect("the-nonce", "handoff-1")

    async def test_a_vat_number_is_read_from_the_tax_id(self):
        self.assertEqual(hmrc_integration.vrn_of("GB 123 4567 89"), "123456789")
        self.assertIsNone(hmrc_integration.vrn_of("GB12345"))


class FraudHeadersTest(TestCase):
    async def test_web_app_via_server_format(self):
        headers = _fraud.build(
            browser={"device_id": "beec798b-b366-47fa-b1f8-92cede14a1ce", "user_agent": "Mozilla/5.0 (X11)",
                     "screens": [{"width": 1920, "height": 1080, "scaling_factor": 1, "colour_depth": 16}],
                     "window": {"width": 1256, "height": 803}, "timezone_offset": -75},
            client_ip="198.51.100.0", client_ip_at="2020-09-21T14:30:05.123Z", client_port=12345,
            user_ids={"fullfinity": "db:7"},
            multi_factor=[{"type": "TOTP", "timestamp": "2021-11-21T13:20Z", "unique_reference": "0283da60"}],
            vendor_ip="203.0.113.6", forwarded=[("203.0.113.6", "198.51.100.0")], product_name="Fullfinity",
            versions={"fullfinity": "1.0.0"}, licence_ids={"fullfinity": "8D7963"},
        )
        self.assertEqual(headers, {
            "Gov-Client-Connection-Method": "WEB_APP_VIA_SERVER",
            "Gov-Client-Browser-JS-User-Agent": "Mozilla/5.0 (X11)",
            "Gov-Client-Device-ID": "beec798b-b366-47fa-b1f8-92cede14a1ce",
            "Gov-Client-Multi-Factor": "type=TOTP&timestamp=2021-11-21T13%3A20Z&unique-reference=0283da60",
            "Gov-Client-Public-IP": "198.51.100.0",
            "Gov-Client-Public-IP-Timestamp": "2020-09-21T14:30:05.123Z",
            "Gov-Client-Public-Port": "12345",
            "Gov-Client-Screens": "width=1920&height=1080&scaling-factor=1&colour-depth=16",
            "Gov-Client-Timezone": "UTC-01:15",
            "Gov-Client-User-IDs": "fullfinity=db%3A7",
            "Gov-Client-Window-Size": "width=1256&height=803",
            "Gov-Vendor-Forwarded": "by=203.0.113.6&for=198.51.100.0",
            "Gov-Vendor-License-IDs": "fullfinity=8D7963",
            "Gov-Vendor-Product-Name": "Fullfinity",
            "Gov-Vendor-Public-IP": "203.0.113.6",
            "Gov-Vendor-Version": "fullfinity=1.0.0",
        })

    async def test_what_cannot_be_collected_is_left_out(self):
        headers = _fraud.build(browser=None, client_ip=None, client_ip_at=None, client_port=None, user_ids={},
                               multi_factor=[], vendor_ip=None, forwarded=[], product_name="Fullfinity",
                               versions={"fullfinity": "1.0.0"}, licence_ids={})
        self.assertEqual(set(headers), {"Gov-Client-Connection-Method", "Gov-Vendor-Product-Name", "Gov-Vendor-Version"})
