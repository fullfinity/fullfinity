# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Stripe Tax against Stripe's REAL test environment — opt-in.

The mock proves the requests have Stripe's published shapes; this proves Stripe agrees. It runs
only where `STRIPE_TAX_SANDBOX_KEY` (a restricted TEST key, rk_test_…) is set in the local,
git-ignored config, on a Stripe test account with Stripe Tax active and registered in
Washington state. Everywhere else — CI included — it is skipped.

Run with:
    ./fullfinity-server -c config.yaml test --module tax_stripe -k LiveSandbox
"""
import uuid
from datetime import date, timedelta

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.config import get_config
from fullfinity.engine.testing import TestCase


class StripeTaxLiveSandboxTest(TestCase):
    async def setUp(self):
        await super().setUp()
        key = get_config("STRIPE_TAX_SANDBOX_KEY", None)
        if not key or not str(key).startswith(("rk_test_", "sk_test_")):
            self.skipTest("No Stripe test key configured (STRIPE_TAX_SANDBOX_KEY).")
        usa = await get_model("Country").filter(code="USA").first()
        self.usd = await get_model("Currency").filter(name="USD").include_archived().first()
        # Stripe keeps every reference forever, and references name the company: a fresh name
        # per run keeps this run's INV-00001 from meeting the last run's.
        self.company = (await get_model("Company").create(
            name=f"Live Check {uuid.uuid4().hex[:8]}", currency=self.usd.id, country=usa.id,
        ))[0]
        washington = await get_model("CountryState").filter(code="US-WA").first()
        self.customer = (await get_model("Contact").create(
            name="Pike Place Roasters", is_customer=True, street="1912 Pike Pl", city="Seattle",
            state=washington.id, zip="98101", country=usa.id,
        ))[0]
        product = (await get_model("Product").create(name="Espresso Grinder"))[0]
        self.grinder = await get_model("ProductVariant").filter(product=product.id).first()
        Integration = get_model("Integration")
        module = await get_model("Module").filter(identifier="tax_stripe").first()
        integration = await Integration.filter(identifier="tax_stripe").first()
        if integration is None:
            integration = (await Integration.create(
                name="Stripe Tax", identifier="tax_stripe", module=module.id, integration_category="Accounting",
            ))[0]
        with as_company(self.company.id):
            await integration.update(enabled=True, integration_mode="Test", sandbox_url=None,
                                     stripe_tax_key=str(key))
        self.integration = integration

    async def _post(self, *amounts):
        FinancialDocument = get_model("FinancialDocument")
        journal = await get_model("Journal").resolve_default(self.company.id, "Sale")
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type="Customer Invoice", contact=self.customer.id, company=self.company.id,
                journal=journal.id, currency=self.usd.id, date=date.today(),
                due_date=date.today() + timedelta(days=30),
            ))[0]
            await document.update(lines=[
                ["create", {"description": "Grinder", "quantity": 1.0, "unit_price": amount,
                            "product": self.grinder.id, "taxes": [["set", []]]}]
                for amount in amounts
            ])
            document = await FinancialDocument.filter(id=document.id).first()
            await document.post()
            return await FinancialDocument.filter(id=document.id).prefetch_related("lines", "lines__taxes").first()

    async def test_the_account_reads_back(self):
        with as_company(self.company.id):
            integration = await get_model("Integration").stripe_tax_for(self.company.id)
            await integration.stripe_tax_refresh()
            integration = await get_model("Integration").stripe_tax_for(self.company.id)
            self.assertEqual(integration.stripe_tax_status, "Active")
            self.assertIn("Washington", integration.stripe_tax_collecting_in)

    async def test_an_invoice_its_credit_note_and_a_cancellation(self):
        invoice = await self._post(100.0, 50.0)
        print("LIVE invoice", invoice.number, "tax", invoice.total_tax, "stripe", invoice.stripe_tax_amount,
              "state", invoice.stripe_tax_state, invoice.stripe_tax_message,
              "taxes", sorted(t.name for t in invoice.lines[0].taxes))
        self.assertEqual(invoice.stripe_tax_state, "Reported", invoice.stripe_tax_message)
        self.assertGreater(invoice.total_tax, 0)
        self.assertLessEqual(abs(invoice.total_tax - invoice.stripe_tax_amount), 0.011)

        # Refund the 50.00 line.
        with as_company(self.company.id):
            await invoice.action_create_reversal()
        FinancialDocument = get_model("FinancialDocument")
        credit = await FinancialDocument.filter(source_document=invoice.number, company=self.company.id
                                                ).prefetch_related("lines").first()
        keep = next(line for line in credit.lines if line.unit_price == 50.0)
        with as_company(self.company.id):
            await get_model("FinancialDocumentLine").filter(
                financial_document=credit.id, id__neq=keep.id).delete()
            credit = await FinancialDocument.filter(id=credit.id).first()
            await credit.post()
        credit = await FinancialDocument.filter(id=credit.id).first()
        print("LIVE credit", credit.number, credit.stripe_tax_state, credit.stripe_tax_message)
        self.assertEqual(credit.stripe_tax_state, "Reported", credit.stripe_tax_message)

        other = await self._post(30.0)
        with as_company(self.company.id):
            await other.cancel()
        other = await FinancialDocument.filter(id=other.id).first()
        print("LIVE cancelled", other.number, other.stripe_tax_state)
        self.assertEqual(other.stripe_tax_state, "Reversed")
