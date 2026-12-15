# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Stripe Tax driven end to end over REAL HTTP, against a spec-shaped mock.

`tests/stripe_tax_mock.py` serves the Stripe Tax API's published shapes — calculations whose
line items appear only when expanded, integer minor units, references unique across every
transaction, negative reversal amounts that cannot exceed what is left — for an account
registered in Washington only (Seattle: 6.5% state + 3.85% city). The integration's Sandbox
URL points at it; nothing here is patched except the mock's own failure knobs.

Run with:
    ./fullfinity-server -c config.yaml test --module tax_stripe -k AgainstMock
"""
import importlib.util
import os
import threading
from contextlib import contextmanager
from datetime import date, timedelta
from unittest.mock import patch

import httpx

from fullfinity.engine.base import UserError, as_company, get_model, utc_now
from fullfinity.engine.testing import TestCase


def _stamp(document):
    """The creation stamp a Stripe Tax reference carries (financial_document_stripe_tax)."""
    from fullfinity.engine.base import epoch_seconds
    made = document.created_date
    return f"{epoch_seconds(made)}{made.microsecond:06d}"


def _load_mock():
    """`tests/` is not an importable package, so load the mock by path."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    spec = importlib.util.spec_from_file_location(
        "stripe_tax_mock", os.path.join(root, "tests", "stripe_tax_mock.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextmanager
def _mock_knob(header, value, path_contains=""):
    """Turn one of the mock's knobs on for requests whose URL contains `path_contains`."""
    original = httpx.AsyncClient.request

    async def request(client, method, url, **kwargs):
        if path_contains in str(url):
            headers = dict(kwargs.pop("headers", None) or {})
            headers[header] = value
            kwargs["headers"] = headers
        return await original(client, method, url, **kwargs)

    with patch.object(httpx.AsyncClient, "request", request):
        yield


class StripeTaxAgainstMockTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        cls.mock = _load_mock()
        cls.server = cls.mock.serve(port=0, quiet=True)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    async def tearDownClass(cls):
        cls.server.shutdown()

    async def setUp(self):
        await super().setUp()
        # Each test's database work is rolled back, so document numbers repeat; the mock's
        # account must start empty too, or a repeated number reads as a reference reused.
        for key in ("calculations", "transactions"):
            self.mock.STATE[key].clear()
        self.mock.STATE["references"].clear()
        self.mock.STATE["requests"].clear()
        Country = get_model("Country")
        usa = await Country.filter(code="USA").first()
        usd = await get_model("Currency").filter(name="USD").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Puget Sound Supply Co", currency=usd.id, country=usa.id,
        ))[0]
        self.usd = usd
        States = get_model("CountryState")
        washington = await States.filter(code="US-WA").first()
        oregon = await States.filter(code="US-OR").first()
        Contact = get_model("Contact")
        self.seattle = (await Contact.create(
            name="Pike Place Roasters", is_customer=True, street="85 Pike St", city="Seattle",
            state=washington.id, zip="98101", country=usa.id,
        ))[0]
        self.portland = (await Contact.create(
            name="Rose City Books", is_customer=True, street="1005 W Burnside St", city="Portland",
            state=oregon.id, zip="97209", country=usa.id,
        ))[0]
        product = (await get_model("Product").create(name="Espresso Grinder"))[0]
        self.grinder = await get_model("ProductVariant").filter(product=product.id).first()

        Integration = get_model("Integration")
        module = await get_model("Module").filter(identifier="tax_stripe").first()
        integration = await Integration.filter(identifier="tax_stripe").first()
        if integration is None:
            integration = (await Integration.create(
                name="Stripe Tax", identifier="tax_stripe", module=module.id,
                integration_category="Accounting",
            ))[0]
        with as_company(self.company.id):
            await integration.update(
                enabled=True, integration_mode="Test", sandbox_url=self.base_url,
                stripe_tax_key="rk_test_mock",
            )
        self.integration = integration

    async def _integration(self):
        return await get_model("Integration").stripe_tax_for(self.company.id)

    async def _invoice(self, contact, *amounts, doc_type="Customer Invoice"):
        FinancialDocument = get_model("FinancialDocument")
        journal = await get_model("Journal").resolve_default(self.company.id, "Sale")
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type=doc_type, contact=contact.id, company=self.company.id, journal=journal.id,
                currency=self.usd.id, date=date.today(), due_date=date.today() + timedelta(days=30),
            ))[0]
            await document.update(lines=[
                ["create", {"description": f"Item {index}", "quantity": 1.0, "unit_price": amount,
                            "product": self.grinder.id, "taxes": [["set", []]]}]
                for index, amount in enumerate(amounts)
            ])
            return await FinancialDocument.filter(id=document.id).first()

    async def _post(self, document):
        with as_company(self.company.id):
            await document.post()
            return await get_model("FinancialDocument").filter(id=document.id).prefetch_related(
                "lines", "lines__taxes").first()

    def _last(self, path):
        return [r for r in self.mock.STATE["requests"] if r["path"].endswith(path)][-1]

    async def test_the_sandbox_override_is_what_the_provider_calls(self):
        """If this fails, nothing else in this file is testing what it claims to."""
        integration = await self._integration()
        with as_company(self.company.id):
            self.assertEqual(await integration.api_base_url("https://api.stripe.com", "https://api.stripe.com"),
                             self.base_url)

    async def test_posting_an_invoice_charges_and_records_stripes_tax(self):
        invoice = await self._post(await self._invoice(self.seattle, 100.0, 50.0))

        names = sorted(tax.name for tax in invoice.lines[0].taxes)
        self.assertEqual(names, ["Seattle Sales and Use Tax 3.85%", "Washington Sales and Use Tax 6.5%"])
        # 100 → 6.50 + 3.85; 50 → 3.25 + 1.925 (1.93). Stripe rounds each jurisdiction; the
        # line's total rounds once — both 5.18 here.
        self.assertAlmostEqual(invoice.total_tax, 15.53, places=2)
        self.assertAlmostEqual(invoice.stripe_tax_amount, 15.53, places=2)
        # The company is named too: one Stripe account may serve several companies.
        self.assertEqual((invoice.stripe_tax_state, invoice.stripe_tax_reference),
                         ("Reported", f"{invoice.number} · Puget Sound Supply Co · {_stamp(invoice)}"))
        self.assertTrue(all(line.stripe_tax_line_item for line in invoice.lines))

        sent = self._last("/tax/calculations")
        self.assertEqual(sent["body"]["customer_details"]["address"]["postal_code"], "98101")
        self.assertEqual(sent["body"]["customer_details"]["address"]["state"], "WA")
        self.assertEqual([item["amount"] for item in sent["body"]["line_items"]], ["10000", "5000"])
        self.assertEqual(sent["version"], "2026-11-18.endive")

        # The tax is booked to the tax payable, not lost in revenue.
        await invoice.fetch_related("entry", "entry__lines", "entry__lines__account")
        payable = await get_model("Account").resolve_role("tax_payable", company_id=self.company.id)
        booked = sum(line.credit - line.debit for line in invoice.entry.lines if line.account_id == payable.id)
        self.assertAlmostEqual(booked, 15.53, places=2)

    async def test_an_invoicing_user_posts_with_stripe_tax(self):
        """The person posting is a billing user, not an administrator: they cannot read the
        integration's key, create taxes or write the document's Stripe fields by hand — and
        none of that may stop them posting."""
        invoice = await self._invoice(self.seattle, 100.0)
        user = await self.role_user("invoicing_user")
        await user.update(default_company=self.company.id)
        async with self.act_as_role("invoicing_user"):
            with as_company(self.company.id):
                await invoice.post()
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual((invoice.state, invoice.stripe_tax_state), ("Posted", "Reported"))
        self.assertAlmostEqual(invoice.total_tax, 10.35, places=2)

    async def test_where_the_account_is_not_registered_no_tax_is_charged(self):
        invoice = await self._post(await self._invoice(self.portland, 100.0))
        self.assertEqual(list(invoice.lines[0].taxes), [])
        self.assertEqual(invoice.total_tax, 0)
        self.assertEqual(invoice.stripe_tax_state, "Reported")

    async def test_an_exempt_customer_is_charged_nothing(self):
        await self.seattle.update(stripe_tax_exempt=True)
        invoice = await self._post(await self._invoice(self.seattle, 100.0))
        self.assertEqual(invoice.total_tax, 0)
        self.assertEqual(self._last("/tax/calculations")["body"]["customer_details"]["taxability_override"],
                         "customer_exempt")

    async def test_a_jurisdiction_rate_is_one_tax_reused(self):
        first = await self._post(await self._invoice(self.seattle, 10.0))
        second = await self._post(await self._invoice(self.seattle, 20.0))
        self.assertEqual(sorted(t.id for t in first.lines[0].taxes), sorted(t.id for t in second.lines[0].taxes))

    async def test_a_discount_line_lowers_what_stripe_taxes(self):
        invoice = await self._invoice(self.seattle, 100.0, -10.0)
        invoice = await self._post(invoice)
        sent = self._last("/tax/calculations")
        self.assertEqual([item["amount"] for item in sent["body"]["line_items"]], ["9000"])
        discount = next(line for line in invoice.lines if line.subtotal < 0)
        self.assertEqual(len(discount.taxes), 2)
        # Stripe: 5.85 + 3.47 = 9.32. Books: 10.35 − 1.04 (each line rounds once) = 9.31.
        # The cent is shown beside the total on the Stripe Tax tab, never hidden.
        self.assertAlmostEqual(invoice.stripe_tax_amount, 9.32, places=2)
        self.assertLessEqual(abs(invoice.total_tax - invoice.stripe_tax_amount), 0.011)

    async def test_a_credit_note_reverses_the_lines_it_refunds(self):
        invoice = await self._post(await self._invoice(self.seattle, 100.0, 50.0))
        with as_company(self.company.id):
            await invoice.action_create_reversal()
        FinancialDocument = get_model("FinancialDocument")
        credit = await FinancialDocument.filter(source_document=invoice.number).prefetch_related("lines").first()
        # Refund only the 50.00 line.
        keep = next(line for line in credit.lines if line.unit_price == 50.0)
        with as_company(self.company.id):
            await get_model("FinancialDocumentLine").filter(
                financial_document=credit.id, id__neq=keep.id).delete()
        credit = await self._post(await FinancialDocument.filter(id=credit.id).first())

        self.assertEqual(credit.stripe_tax_state, "Reported")
        sent = self._last("/create_reversal")["body"]
        original_line = next(line for line in invoice.lines if line.unit_price == 50.0)
        self.assertEqual(sent["mode"], "partial")
        self.assertEqual(sent["original_transaction"], invoice.stripe_tax_transaction)
        self.assertEqual(sent["line_items"], [{
            "original_line_item": original_line.stripe_tax_line_item, "reference": str(credit.lines[0].id),
            "amount": "-5000", "amount_tax": "-518",
        }])

    async def test_a_credit_line_reverses_the_sale_of_the_line_it_names(self):
        """A credit note written rather than copied (a subscription's proration credit) names
        the invoice line it gives back (`reversed_line`); it is reversed against THAT sale, not
        another invoice of the customer's (#416)."""
        older = await self._post(await self._invoice(self.seattle, 100.0, 50.0))
        newer = await self._post(await self._invoice(self.seattle, 12.5))
        credit = await self._invoice(self.seattle, 20.0, doc_type="Credit Note")
        original_line = next(line for line in older.lines if line.unit_price == 50.0)
        with as_company(self.company.id):
            await get_model("FinancialDocumentLine").filter(financial_document=credit.id).update(
                reversed_line=original_line.id)
        credit = await self._post(credit)

        self.assertEqual(credit.stripe_tax_state, "Reported", credit.stripe_tax_message)
        sent = self._last("/create_reversal")["body"]
        self.assertEqual(sent["original_transaction"], older.stripe_tax_transaction)
        self.assertNotEqual(sent["original_transaction"], newer.stripe_tax_transaction)
        [item] = sent["line_items"]
        self.assertEqual((item["original_line_item"], item["amount"]),
                         (original_line.stripe_tax_line_item, "-2000"))

    async def test_cancelling_a_recorded_invoice_reverses_it(self):
        invoice = await self._post(await self._invoice(self.seattle, 100.0))
        with as_company(self.company.id):
            await invoice.cancel()
        sent = self._last("/create_reversal")["body"]
        self.assertEqual((sent["mode"], sent["reference"]),
                         ("full", f"{invoice.number} · Puget Sound Supply Co · {_stamp(invoice)} (void)"))
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual(invoice.stripe_tax_state, "Reversed")

        # Posted again, it is a sale again — under a reference of its own.
        with as_company(self.company.id):
            await invoice.reset()
        invoice = await self._post(await get_model("FinancialDocument").filter(id=invoice.id).first())
        self.assertEqual((invoice.stripe_tax_state, invoice.stripe_tax_reference),
                         ("Reported", f"{invoice.number} · Puget Sound Supply Co · {_stamp(invoice)} #2"))

    async def test_stripe_down_at_reporting_leaves_the_invoice_posted_and_failed(self):
        invoice = await self._invoice(self.seattle, 100.0)
        with _mock_knob("X-Mock-Status", "503", "create_from_calculation"):
            invoice = await self._post(invoice)
        self.assertEqual((invoice.state, invoice.stripe_tax_state), ("Posted", "Failed"))
        self.assertIn("Stripe Tax", invoice.stripe_tax_message)

        # The sweep sends it once Stripe answers.
        with as_company(self.company.id):
            sent = await get_model("FinancialDocument").stripe_tax_retry_reports(await self._integration())
        self.assertEqual(sent, 1)
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual(invoice.stripe_tax_state, "Reported")

    async def test_an_inactive_account_is_named(self):
        invoice = await self._invoice(self.seattle, 100.0)
        with _mock_knob("X-Mock-Inactive", "1", "/tax/calculations"):
            with self.assertRaises(UserError) as raised:
                await self._post(invoice)
        self.assertIn("head office", str(raised.exception))
        self.assertEqual((await get_model("FinancialDocument").filter(id=invoice.id).first()).state, "Draft")

    async def test_a_key_for_the_wrong_mode_is_refused(self):
        with as_company(self.company.id):
            await self.integration.update(stripe_tax_key="rk_live_mock")
        invoice = await self._invoice(self.seattle, 100.0)
        with self.assertRaises(UserError) as raised:
            await self._post(invoice)
        self.assertIn("live key", str(raised.exception))

    async def test_a_us_address_needs_a_zip_code(self):
        await self.seattle.update(zip=None)
        with self.assertRaises(UserError) as raised:
            await self._post(await self._invoice(self.seattle, 100.0))
        self.assertIn("ZIP", str(raised.exception))

    async def test_sync_now_reads_the_account(self):
        integration = await self._integration()
        with as_company(self.company.id):
            result = await integration.sync_now()
            integration = await self._integration()
            # Company-scoped: read for the company it was written for.
            self.assertEqual(integration.stripe_tax_status, "Active")
            self.assertIn("Washington", integration.stripe_tax_collecting_in)
        self.assertEqual(result["color"], "green")
        code = await get_model("StripeTaxCode").filter(code="txcd_10103001").first()
        self.assertIsNotNone(code)

    async def test_the_sweep_rereads_the_status_once_a_day(self):
        # The sweep compared a stored (naive UTC) check time with an aware "now" and raised on
        # every pass after the first check, so the daily re-read stopped for good.
        integration = await self._integration()
        Integration = get_model("Integration")
        with as_company(self.company.id):
            await integration.update(stripe_tax_checked_on=utc_now() - timedelta(hours=2))
        await Integration.sync_stripe_tax()              # checked recently: no re-read
        with as_company(self.company.id):
            fresh = await Integration.filter(id=integration.id).first()
            self.assertLess(utc_now() - fresh.stripe_tax_checked_on, timedelta(hours=3))
            self.assertGreater(utc_now() - fresh.stripe_tax_checked_on, timedelta(hours=1))
            await fresh.update(stripe_tax_checked_on=utc_now() - timedelta(days=2))
        await Integration.sync_stripe_tax()              # a day old: read again
        with as_company(self.company.id):
            fresh = await Integration.filter(id=integration.id).first()
            self.assertLess(utc_now() - fresh.stripe_tax_checked_on, timedelta(minutes=5))
