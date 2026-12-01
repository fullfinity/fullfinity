# SPDX-License-Identifier: Apache-2.0
"""The small-business exemption (Kleinunternehmerregelung, § 19 UStG).

A business under the turnover thresholds charges no VAT, and every invoice it issues must say
so. The pack ships the tax that does both: no VAT on the line, and the legal note printed on
the invoice — the same wording an e-invoice carries as its exemption reason.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_de -k test_small_business_exemption
"""

from datetime import date, timedelta

from fullfinity.engine.base import get_model, elevate
from fullfinity.engine.reports import generate_pdf_bytes
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase

NOTE = "Gemäß § 19 UStG wird keine Umsatzsteuer berechnet."


class SmallBusinessExemptionTest(InvoicingGapsTestBase):
    async def setUp(self):
        await super().setUp()
        self.tax = await get_model("Tax").filter(identifier="de_kleinunternehmer").first()
        germany = await get_model("Country").filter(code="DEU").first()
        # A Kleinunternehmer has a Steuernummer and, typically, no USt-IdNr.
        await self.company_a.update(country=germany.id, tax_number=None, local_tax_number="21/815/08150", legal_form="e.K.")

    async def _posted(self):
        FinancialDocument = get_model("FinancialDocument")
        invoice = (await FinancialDocument.create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company_a.id, currency=self.usd.id, date=date.today(),
            due_date=date.today() + timedelta(days=30),
        ))[0]
        await invoice.update(lines=[["create", {
            "description": "Logo design", "quantity": 1.0, "unit_price": 800.0,
            "account": self.income_account.id, "taxes": [["link", self.tax.id]],
        }]])
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        await invoice.post()
        return await FinancialDocument.filter(id=invoice.id).first()

    async def test_the_tax_is_shipped_as_an_exemption_with_its_note(self):
        self.assertIsNotNone(self.tax, "the § 19 UStG tax is not shipped")
        self.assertEqual((self.tax.rate, self.tax.applies_on, self.tax.vat_category), (0.0, "Sale", "Exempt"))
        self.assertEqual(self.tax.exemption_reason, NOTE)
        # The VATEX code list has no code for § 19 UStG — the wording alone states it.
        self.assertFalse(self.tax.exemption_reason_code)

    async def test_an_invoice_charges_no_vat_and_states_why(self):
        """Posts without a USt-IdNr. (it charges no tax), and the printed invoice carries the
        note — in its data and on the rendered page."""
        invoice = await self._posted()
        self.assertEqual(invoice.state, "Posted")
        self.assertEqual(invoice.total_tax, 0.0)
        self.assertEqual(invoice.total_amount, 800.0)
        data = await invoice.report_invoice_data()
        self.assertEqual([m["reason"] for m in data["tax_mentions"]], [NOTE])

        admin = await self.ensure_admin_user()
        await admin.update(default_company=self.company_a.id)
        self.act_as(admin)
        report = await get_model("ReportAction").filter(identifier="financial_document_print").first()
        await report.update(report_type="HTML")
        content, _fn, _mt = await generate_pdf_bytes(
            report_id=report.id, model="FinancialDocument", instance_ids=[invoice.id]
        )
        self.assertIn(NOTE, content.decode())

    async def test_a_company_that_adopted_earlier_gets_the_tax(self):
        """The extension step adopts the tax for a company that took the pack before it was
        shipped, so it appears in that company's tax pickers."""
        module = await get_model("Module").filter(identifier="l10n_de").first()
        currency = await get_model("Currency").filter(name="EUR").include_archived().first()
        germany = await get_model("Country").filter(code="DEU").first()
        company = (await get_model("Company").create(name="Früh GmbH", currency=currency.id, country=germany.id))[0]
        FkTaxCompany = get_model("FkTaxCompany")
        with elevate():
            await get_model("Configuration").adopt_localization(module, company.id)
            await FkTaxCompany.filter(tax=self.tax.id, company=company.id).delete()
        await get_model("Configuration").extend_adopted_localization(
            "l10n_de", f"l10n_de_small_business_adopted_test_{company.id}"
        )
        self.assertTrue(await FkTaxCompany.filter(tax=self.tax.id, company=company.id).first())

    async def test_an_update_gives_the_shipped_taxes_their_vatex_code(self):
        """A database whose cross-border taxes predate their VATEX code gets it on update —
        and a tax somebody reclassified keeps its own treatment, with no code beside it."""
        Tax = get_model("Tax")
        ic = await Tax.filter(identifier="de_mwst_ig_lieferung").first()
        export = await Tax.filter(identifier="de_mwst_ausfuhr").first()
        await ic.update(exemption_reason_code=None)
        await export.update(exemption_reason_code=None, vat_category="Exempt")
        await Tax.apply_shipped_treatments("l10n_de")
        ic = await Tax.filter(id=ic.id).first()
        export = await Tax.filter(id=export.id).first()
        self.assertEqual(ic.exemption_reason_code, "VATEX-EU-IC")
        self.assertFalse(export.exemption_reason_code)
