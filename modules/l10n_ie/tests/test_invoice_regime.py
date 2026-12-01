# SPDX-License-Identifier: Apache-2.0
"""What an Irish VAT invoice and credit note must say, and what posting refuses without it.

Revenue, "Information required on a VAT invoice" and "What information is required on a VAT
credit note": the supply date on every invoice, the notations "reverse charge applies" and
"intra-Community supply of goods", a credit note that gives its reason and cross-refers to the
original invoice — and, on an invoice or credit note in another currency, the VAT in euro
(S.I. 639/2010 reg. 20(8)) with the rest of "the corresponding figures in Euro" Revenue asks
for: the total before VAT and the total, at the exchange rate used.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_ie -k test_invoice_regime
"""

from datetime import date, timedelta

import importlib
import re

from fullfinity.engine.base import UserError, as_company, elevate, get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.reports import generate_pdf_bytes
from fullfinity.engine.testing import TestCase


class IrelandInvoiceRegimeTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.ireland = await Country.filter(code="IRL").first()
        self.france = await Country.filter(code="FRA").first()
        Currency = get_model("Currency")
        self.eur = await Currency.filter(name="EUR").include_archived().first()
        self.usd = await Currency.filter(name="USD").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Corrib Software Ltd", currency=self.eur.id, country=self.ireland.id,
            tax_number="IE3668997OH",
        ))[0]
        module = await get_model("Module").filter(identifier="l10n_ie").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        self.taxes = {t.identifier: t for t in await get_model("Tax").filter(identifier__startswith="ie_").all()}
        product = (await get_model("Product").create(name="Licence", supply_type="Goods"))[0]
        self.goods = await get_model("ProductVariant").filter(product=product.id).first()
        self.local = (await get_model("Contact").create(
            name="Galway Bay Ltd", country=self.ireland.id, is_customer=True,
        ))[0]
        self.eu = (await get_model("Contact").create(
            name="Lyon Négoce SARL", country=self.france.id, is_customer=True, tax_number="FR40303265045",
        ))[0]

    async def _draft(self, contact, tax, doc_type="Customer Invoice", currency=None, **vals):
        FinancialDocument = get_model("FinancialDocument")
        journal = await get_model("Journal").resolve_default(self.company.id, "Sale")
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type=doc_type, contact=contact.id, company=self.company.id, journal=journal.id,
                currency=(currency or self.eur).id, date=date.today(),
                due_date=date.today() + timedelta(days=30), **vals,
            ))[0]
            await document.update(lines=[["create", {
                "description": "Item", "quantity": 1.0, "unit_price": 100.0, "product": self.goods.id,
                "taxes": [["set", [self.taxes[tax].id]]],
            }]])
        return await FinancialDocument.filter(id=document.id).first()

    async def _refusal(self, document):
        try:
            with as_company(self.company.id):
                await document.post()
        except UserError as error:
            return str(error)
        self.fail("posting was not refused")

    async def test_the_regime_is_seeded_for_ireland(self):
        regime = await get_model("InvoiceRegime").filter(identifier="ie_invoice_regime").prefetch_related("country").first()
        self.assertEqual(regime.country.identifier, "country_ie")
        self.assertEqual(
            (regime.tax_id_label, regime.registry_label, regime.show_supply_date, regime.company_currency_amounts,
             regime.credit_note_cites_invoice, regime.credit_note_states_reason, regime.require_seller_tax_id),
            ("VAT No.", "CRO No.", True, "Totals", True, True, True),
        )

    async def test_a_credit_note_without_its_reason_is_refused(self):
        note = await self._draft(self.local, "ie_vat_23", "Credit Note", source_document="INV/2026/0001")
        self.assertIn("Reason", await self._refusal(note))

    async def test_a_credit_note_without_the_original_invoice_is_refused(self):
        note = await self._draft(self.local, "ie_vat_23", "Credit Note", credit_reason="Goods returned")
        self.assertIn("Source", await self._refusal(note))

    async def test_a_credit_note_with_both_posts(self):
        note = await self._draft(
            self.local, "ie_vat_23", "Credit Note", source_document="INV/2026/0001", credit_reason="Goods returned",
        )
        with as_company(self.company.id):
            await note.post()
        note = await get_model("FinancialDocument").filter(id=note.id).first()
        self.assertEqual(note.state, "Posted")

    async def test_every_invoice_states_its_supply_date(self):
        invoice = await self._draft(self.local, "ie_vat_23")
        supply = (await invoice.report_invoice_data())["supply"]
        self.assertEqual(supply["start"], invoice.date)

    async def test_the_notations_revenue_requires(self):
        goods = await self._draft(self.eu, "ie_vat_ic_goods")
        data = await goods.report_invoice_data()
        self.assertEqual([m["reason"] for m in data["tax_mentions"]], ["Intra-Community supply of goods"])
        services = await self._draft(self.eu, "ie_vat_eu_services")
        data = await services.report_invoice_data()
        self.assertEqual([m["reason"] for m in data["tax_mentions"]], ["Reverse charge applies"])
        self.assertTrue(data["reverse_charge"])

    async def _render_html(self, document):
        # A print always has someone printing it; tests otherwise run with no user.
        admin = await self.ensure_admin_user()
        await admin.update(default_company=self.company.id)
        self.act_as(admin)
        report = await get_model("ReportAction").filter(identifier="financial_document_print").first()
        await report.update(report_type="HTML")  # inspect HTML directly; rolled back
        content, _filename, _mimetype = await generate_pdf_bytes(
            report_id=report.id, model="FinancialDocument", instance_ids=[document.id]
        )
        return content.decode()

    async def test_a_dollar_invoice_states_its_vat_and_totals_in_euro(self):
        # $100 at 23% is $23 of VAT; at 0.8 euro to the dollar, €80 + €18.40 = €98.40.
        invoice = await self._draft(self.local, "ie_vat_23", currency=self.usd, exchange_rate=0.8)
        with as_company(self.company.id):
            await invoice.post()
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        stated = (await invoice.report_invoice_data())["company_currency_tax"]
        self.assertEqual(
            (stated["currency_name"], stated["rate"], stated["totals"], stated["all_amounts"]),
            ("EUR", 0.8, True, False),
        )
        self.assertEqual((stated["subtotal"], stated["amount"], stated["total"]), (80.0, 18.4, 98.4))

        html = await self._render_html(invoice)
        for anchor in ("inv_company_currency_subtotal", "inv_company_currency_tax",
                       "inv_company_currency_total", "inv_company_currency_rate"):
            self.assertIn(f'data-anchor="{anchor}"', html)
        self.assertIn("Tax in EUR", html)
        self.assertIn("Total in EUR", html)
        # Punctuated the way the English reader writes numbers — a currency carries no
        # separators of its own, so an Irish invoice in English reads €18.40, never €18,40.
        self.assertIn("€18.40", html)
        self.assertIn("€98.40", html)

    async def test_a_dollar_credit_note_states_its_vat_in_euro(self):
        # Reg. 20(8) covers "an invoice or other document" — a credit note too.
        note = await self._draft(
            self.local, "ie_vat_23", "Credit Note", currency=self.usd, exchange_rate=0.8,
            source_document="INV/2026/0001", credit_reason="Goods returned",
        )
        stated = (await note.report_invoice_data())["company_currency_tax"]
        self.assertEqual((stated["currency_name"], stated["amount"], stated["total"]), ("EUR", 18.4, 98.4))

    async def test_a_euro_invoice_states_nothing_twice(self):
        invoice = await self._draft(self.local, "ie_vat_23")
        self.assertIsNone((await invoice.report_invoice_data())["company_currency_tax"])

    async def test_an_existing_database_moves_to_totals_once(self):
        """A database that seeded the regime when it shipped "Tax" is brought to "Totals" by the
        pack's update — but a regime somebody set to something else keeps it."""
        pack = importlib.import_module("fullfinity.modules.l10n_ie")
        Regime = get_model("InvoiceRegime")
        regime = await Regime.filter(identifier="ie_invoice_regime").first()
        marker = "l10n_ie_invoice_totals_in_euro"

        await regime.update(company_currency_amounts="Tax")
        await set_param(marker, "false")
        await pack.post_update()
        regime = await Regime.filter(identifier="ie_invoice_regime").first()
        self.assertEqual(regime.company_currency_amounts, "Totals")

        await regime.update(company_currency_amounts="Every Amount")
        await set_param(marker, "false")
        await pack.post_update()
        regime = await Regime.filter(identifier="ie_invoice_regime").first()
        self.assertEqual(regime.company_currency_amounts, "Every Amount")
