# SPDX-License-Identifier: Apache-2.0
"""This pack ships New Zealand's invoicing regime (taxable supply information since 1 April
2023), its exempt and zero-rated treatments, and the balance-date-aligned GST periods.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_nz -k test_invoice_regime
"""

from datetime import date, timedelta

from fullfinity.engine.base import UserError, as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class NewZealandInvoiceRegimeTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.new_zealand = await Country.filter(code="NZL").first()
        self.nzd = await get_model("Currency").filter(name="NZD").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Kāpiti Joinery Limited", currency=self.nzd.id, country=self.new_zealand.id,
            tax_number="49-091-850",
        ))[0]
        module = await get_model("Module").filter(identifier="l10n_nz").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        self.gst = await get_model("Tax").filter(identifier="nz_gst_15").first()
        product = (await get_model("Product").create(name="Joinery", supply_type="Goods"))[0]
        self.goods = await get_model("ProductVariant").filter(product=product.id).first()
        self.customer = (await get_model("Contact").create(
            name="Paraparaumu Builders", country=self.new_zealand.id, is_customer=True,
        ))[0]

    async def _credit_note(self, source=None):
        FinancialDocument = get_model("FinancialDocument")
        journal = await get_model("Journal").resolve_default(self.company.id, "Sale")
        values = dict(
            type="Credit Note", contact=self.customer.id, company=self.company.id, journal=journal.id,
            currency=self.nzd.id, date=date.today(), due_date=date.today() + timedelta(days=30),
        )
        if source:
            values["source_document"] = source
        with as_company(self.company.id):
            note = (await FinancialDocument.create(**values))[0]
            await note.update(lines=[["create", {
                "description": "Damaged in transit", "quantity": 1.0, "unit_price": 100.0,
                "product": self.goods.id, "taxes": [["set", [self.gst.id]]],
            }]])
        return await FinancialDocument.filter(id=note.id).first()

    async def test_the_regime_is_seeded_for_the_country(self):
        regime = await get_model("InvoiceRegime").filter(identifier="nz_invoice_regime").first()
        self.assertIsNotNone(regime, "the pack's invoicing regime is not seeded")
        await regime.fetch_related("country")
        self.assertEqual(regime.country.identifier, "country_nz")
        self.assertEqual(
            (regime.tax_id_label, regime.company_currency_amounts, regime.credit_note_cites_invoice,
             regime.credit_note_states_reason, regime.require_seller_tax_id),
            ("GST No.", "Totals", True, False, True),
        )

    async def test_a_correction_without_its_invoice_is_refused(self):
        """Supply correction information must identify the taxable supply information it
        corrects — "An example might be an invoice number" (IR375 p.18)."""
        note = await self._credit_note()
        with self.assertRaises(UserError):
            with as_company(self.company.id):
                await note.post()

        note = await self._credit_note(source="INV/2026/0042")
        with as_company(self.company.id):
            await note.post()
        note = await get_model("FinancialDocument").filter(id=note.id).first()
        self.assertEqual(note.state, "Posted")

    async def test_tax_treatments_are_stated(self):
        Tax = get_model("Tax")
        treatments = {
            tax.identifier: tax.vat_category
            for tax in await Tax.filter(identifier__in=[
                "nz_gst_zero_export", "nz_gst_zero_services", "nz_gst_zero_land",
                "nz_gst_zero_going_concern", "nz_gst_exempt",
            ]).all()
        }
        self.assertEqual(treatments, {
            "nz_gst_zero_export": "Zero Rated", "nz_gst_zero_services": "Zero Rated",
            "nz_gst_zero_land": "Zero Rated", "nz_gst_zero_going_concern": "Zero Rated",
            "nz_gst_exempt": "Exempt",
        })

    async def test_adoption_sets_the_balance_date_and_two_monthly_periods(self):
        """A standard 31 March balance date, and GST filed 2-monthly in periods aligned to it:
        "if you file your GST returns 2-monthly and have a March balance date your taxable
        periods are April-May, June-July, August-September, October-November, December-January,
        February-March" (IR375 p.6)."""
        Configuration = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        self.assertEqual(await CompanyConfig.get_value("fiscal_year_end_month", self.company.id), "March")
        self.assertEqual(await CompanyConfig.get_value("tax_return_period", self.company.id), "Every Two Months")
        periods = await Configuration.tax_return_periods(date(2027, 1, 10), count=6, company_id=self.company.id)
        self.assertEqual(periods, [
            (date(2026, 12, 1), date(2027, 1, 31)),
            (date(2026, 10, 1), date(2026, 11, 30)),
            (date(2026, 8, 1), date(2026, 9, 30)),
            (date(2026, 6, 1), date(2026, 7, 31)),
            (date(2026, 4, 1), date(2026, 5, 31)),
            (date(2026, 2, 1), date(2026, 3, 31)),
        ])

    async def test_six_monthly_periods_end_on_the_balance_date(self):
        Configuration = get_model("Configuration")
        await get_model("CompanyConfig").set_value("tax_return_period", "Every Six Months", self.company.id)
        periods = await Configuration.tax_return_periods(date(2026, 11, 25), count=2, company_id=self.company.id)
        self.assertEqual(periods, [(date(2026, 10, 1), date(2027, 3, 31)), (date(2026, 4, 1), date(2026, 9, 30))])

    async def test_a_two_monthly_filer_may_choose_the_other_months(self):
        """IR375: a 2-monthly filer may file on odd or even months — the grid starts in the
        month chosen (here March: Mar-Apr, May-Jun, ...)."""
        Configuration = get_model("Configuration")
        await get_model("CompanyConfig").set_value("tax_return_quarter_start", "March", self.company.id)
        periods = await Configuration.tax_return_periods(date(2026, 11, 25), count=2, company_id=self.company.id)
        self.assertEqual(periods, [(date(2026, 11, 1), date(2026, 12, 31)), (date(2026, 9, 1), date(2026, 10, 31))])
