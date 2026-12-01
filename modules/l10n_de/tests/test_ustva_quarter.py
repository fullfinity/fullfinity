# SPDX-License-Identifier: Apache-2.0
"""The Umsatzsteuer-Voranmeldung filled from a quarter of trading — every Kennzahl of the USt 1 A
2026 a business reaches, from posted invoices, bills, credit notes and the return's own
correction entries.

A GmbH in Munich in euro adopts the pack (SKR 03) and trades: domestic sales at 19 %, 7 % and
0 %, an intra-community supply, a service to an EU business, an export, a cross-border haulage
job, a service outside Germany, an exempt rent, construction work whose VAT the customer owes,
a triangular sale and a new car to an EU buyer without a VAT number, an uncollectible receivable
written down, VAT owed only because an invoice showed it, and tax owed on a prepayment received
as a small business. It buys at 19 % and 7 %, acquires goods from the EU at 19 %, 7 % and 0 %
and exempt, a new car, services from EU and non-EU businesses, construction work and a
building under § 13b, imports goods through customs, buys as the last purchaser of a triangular
transaction, and has a supplier's bill it will not pay corrected. The year-end deduction of the
special prepayment and a § 15a correction are booked by journal entry.

So that every Kennzahl of the form is fed by a booking, the same books also carry what other
regimes post (one company could not be all of them; the return does not care): corrections of
supplies, purchases and acquisitions at the 16 %/5 % rates of 2020 (Kz 35/36, 95/98), a
flat-rate farmer's sale of wine, ordinary produce and produce to an EU business (§ 24: Kz 76/80,
none, 77), a new car sold to an EU buyer outside the business with its input tax deducted
(§ 2a, § 15 Abs. 4a: Kz 49, 59), and an association's flat-rate input tax (§ 23a: Kz 63).
Checked: every Kennzahl, every box a booking reaches, bases in whole euro, Kz 83 = line 48 -
Kz 39.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_de -k test_ustva_quarter
"""

from datetime import date, timedelta

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class UstvaQuarterTest(TestCase):
    async def setUp(self):
        await super().setUp()
        germany = await get_model("Country").filter(code="DEU").first()
        self.eur = await get_model("Currency").filter(name="EUR").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Isar Handel GmbH", currency=self.eur.id, country=germany.id, tax_number="DE129273398",
            legal_form="GmbH",
        ))[0]
        module = await get_model("Module").filter(identifier="l10n_de").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        self.taxes = {t.identifier: t for t in await get_model("Tax").filter(identifier__startswith="de_").all()}
        product = (await get_model("Product").create(name="Handelsware", supply_type="Goods"))[0]
        self.goods = await get_model("ProductVariant").filter(product=product.id).first()
        self.partner = (await get_model("Contact").create(
            name="Auer Bau KG", country=germany.id, tax_number="DE811115368", is_customer=True, is_vendor=True,
        ))[0]

    async def _post(self, amount, tax, doc_type="Customer Invoice", customs_value=None):
        FinancialDocument = get_model("FinancialDocument")
        journal_type = "Purchase" if doc_type in ("Vendor Bill", "Debit Note") else "Sale"
        journal = await get_model("Journal").resolve_default(self.company.id, journal_type)
        line = {"description": "Position", "quantity": 1.0, "unit_price": amount, "product": self.goods.id,
                "taxes": [["set", [self.taxes[tax].id]]]}
        if customs_value is not None:
            line["customs_value"] = customs_value
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type=doc_type, contact=self.partner.id, company=self.company.id, journal=journal.id,
                currency=self.eur.id, date=date.today(), due_date=date.today() + timedelta(days=30),
            ))[0]
            await document.update(lines=[["create", line]])
            document = await FinancialDocument.filter(id=document.id).first()
            await document.post()
        return document

    async def _book(self, debit_account, credit_account, amount, tax, tagged):
        """A journal entry for one of the return's own corrections, with the tax on the `tagged`
        side ("debit" or "credit")."""
        Account = get_model("Account")
        with elevate():
            debit = await Account.filter(identifier=debit_account).first()
            credit = await Account.filter(identifier=credit_account).first()
        journal = await get_model("Journal").resolve_default(self.company.id, "Miscellaneous")
        with as_company(self.company.id):
            entry = (await get_model("JournalEntry").create(
                date=date.today(), journal=journal.id, currency=self.eur.id, state="Draft",
            ))[0]
            for account, side in ((debit, "debit"), (credit, "credit")):
                vals = {"entry": entry.id, "account": account.id, "label": "UStVA",
                        "debit": amount if side == "debit" else 0.0, "credit": amount if side == "credit" else 0.0}
                if side == tagged:
                    vals.update(tax=self.taxes[tax].id, tax_base=0.0)
                await get_model("JournalEntryLine").create(**vals)
            await entry.post()

    async def _kennzahlen(self):
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        return {box["code"]: box["value"] for box in (await wizard._get_report_data())["statutory_boxes"]}

    async def test_the_ustva_from_a_quarter_of_trading(self):
        # Sales
        await self._post(10000.40, "de_mwst_19")                     # USt 1,900.08
        await self._post(2000.0, "de_mwst_7")                        # USt 140
        await self._post(500.0, "de_mwst_0")
        await self._post(3000.0, "de_mwst_ig_lieferung")
        await self._post(1500.0, "de_mwst_eu_leistung")
        await self._post(2500.0, "de_mwst_ausfuhr")
        await self._post(400.0, "de_mwst_steuerfrei_mit_vst")
        await self._post(800.0, "de_mwst_nicht_steuerbar")
        await self._post(1200.0, "de_mwst_steuerfrei_vermietung")
        await self._post(4000.0, "de_mwst_13b_leistung")
        await self._post(600.0, "de_mwst_dreieck")
        await self._post(20000.0, "de_mwst_ig_neufahrzeug")
        await self._post(1000.0, "de_mwst_uneinbringlich_19", "Credit Note")      # USt -190
        await self._post(100.0, "de_mwst_uneinbringlich_7", "Credit Note")        # USt -7
        await self._post(100.0, "de_mwst_14c")                       # 19 owed
        await self._post(200.0, "de_mwst_nachsteuer")                # 38 owed
        # Purchases
        await self._post(5000.0, "de_input_mwst_19", "Vendor Bill")             # VSt 950
        await self._post(1000.0, "de_input_mwst_7", "Vendor Bill")              # VSt 70
        await self._post(2000.0, "de_input_ig_erwerb_19", "Vendor Bill")        # 380 owed and deducted
        await self._post(1000.0, "de_input_ig_erwerb_7", "Vendor Bill")         # 70
        await self._post(700.0, "de_input_ig_erwerb_0", "Vendor Bill")
        await self._post(300.0, "de_input_ig_erwerb_steuerfrei", "Vendor Bill")
        await self._post(30000.0, "de_input_ig_neufahrzeug_19", "Vendor Bill")  # 5,700
        await self._post(1500.0, "de_input_13b_eu_19", "Vendor Bill")           # 285
        await self._post(600.0, "de_input_13b_drittland_19", "Vendor Bill")     # 114
        await self._post(3000.0, "de_input_13b_inland_19", "Vendor Bill")       # 570
        await self._post(10000.0, "de_input_13b_grest_19", "Vendor Bill")       # 1,900
        await self._post(900.0, "de_input_eust_19", "Vendor Bill", customs_value=1000.0)   # EUSt 190
        await self._post(1000.0, "de_input_dreieck_19", "Vendor Bill")          # 190 owed and deducted
        await self._post(500.0, "de_input_uneinbringlich_19", "Debit Note")     # VSt -95
        # The return's own corrections
        await self._book("de_vat_prepayments", "de_vat_special_prepayment", 1100.0,
                         "de_ustva_sondervorauszahlung", tagged="credit")
        await self._book("de_vat_input_15a_due", "de_vat_prepayments", 200.0,
                         "de_input_berichtigung_15a", tagged="debit")
        # Other regimes: the 2020 rates, § 24, § 2a / § 15 Abs. 4a, § 23a
        await self._post(1000.0, "de_mwst_16")                          # USt 160
        await self._post(200.0, "de_mwst_5", "Credit Note")             # USt -10 (§ 17 reduction)
        await self._post(500.0, "de_input_mwst_16", "Vendor Bill")      # VSt 80
        await self._post(100.0, "de_input_mwst_5", "Vendor Bill")       # VSt 5
        await self._post(1000.0, "de_input_ig_erwerb_16", "Vendor Bill")    # 160 owed and deducted
        await self._post(400.0, "de_input_ig_erwerb_5", "Vendor Bill")      # 20
        await self._post(1000.0, "de_mwst_24_nr2")                      # 190 charged: 112 owed, 78 kept
        await self._post(500.0, "de_mwst_24_nr3")                       # 39 charged, all kept: no box
        await self._post(2000.0, "de_mwst_24_ig")                       # 156 charged, all kept
        await self._post(15000.0, "de_mwst_ig_neufahrzeug_2a")
        await self._book("vat_input_19", "de_vat_prepayments", 2850.0,
                         "de_input_fahrzeuglieferer_15_4a", tagged="debit")
        await self._book("de_vat_input_23a", "de_vat_prepayments", 70.0,
                         "de_input_pauschal_23a", tagged="debit")

        kz = await self._kennzahlen()
        expected = {
            # A. taxable supplies — bases in whole euro
            "81": 9000.0,          # 10,000.40 - 1,000 written down
            "81s": 1710.08,        # 1,900.08 - 190
            "86": 1900.0, "86s": 133.0,  # 2,000 - 100 written down; 140 - 7
            "87": 500.0,
            "35": 800.0, "36": 150.0,  # 1,000 at 16 % less 200 at 5 % credited
            "77": 2000.0,
            "76": 1000.0, "80": 112.0,  # 19 % - 7.8 % flat-rate input tax = 11.2 %
            # B. exempt supplies
            "41": 3000.0, "44": 20000.0, "49": 15000.0,
            "43": 2900.0,          # export 2,500 + haulage 400
            "48": 1200.0,
            # C. intra-community acquisitions
            "91": 300.0, "89": 2000.0, "89s": 380.0, "93": 1000.0, "93s": 70.0, "90": 700.0,
            "95": 1400.0, "98": 180.0, "94": 30000.0, "96": 5700.0,
            # D. § 13b as the recipient
            "46": 1500.0, "47": 285.0, "73": 10000.0, "74": 1900.0,
            "84": 3600.0,          # non-EU service 600 + construction 3,000
            "85": 684.0,
            # E. supplementary
            "42": 600.0, "60": 4000.0, "21": 1500.0, "45": 800.0,
            # 1,710.08 + 133 + 150 + 112 + 380 + 70 + 180 + 5,700 + 285 + 1,900 + 684
            "Z37": 11304.08,
            # F. input tax
            "66": 1200.0,          # 950 + 70 + 80 + 5 + 190 (triangular) - 95 (uncollectible)
            "61": 6330.0,          # 380 + 70 + 160 + 20 + 5,700
            "62": 190.0, "67": 2869.0, "63": 70.0, "59": 2850.0, "64": 200.0,
            # 11,304.08 - 1,200 - 6,330 - 190 - 2,869 - 70 - 2,850 - 200
            "Z45": -2404.92,
            # G. other amounts
            "65": 38.0, "69": 209.0,   # § 14c 19 + triangular 190
            # H.
            "Z48": -2157.92, "39": 1100.0, "83": -3257.92,
            # I. § 17 reductions, also counted above
            "50": -1100.0, "50a": -1000.0, "50b": -100.0, "37": -95.0,
        }
        self.assertEqual({code: kz.get(code) for code in expected}, expected)
        # Every Kennzahl a booking can reach — every box but the form's computed lines — is
        # reached by one here: a box no shipped tax feeds is a line of the return a company
        # in that regime could never fill.
        module = await get_model("Module").filter(identifier="l10n_de").first()
        boxes = await get_model("TaxReportBox").filter(localization=module.id).all()
        self.assertEqual(sorted(box.code for box in boxes), sorted(expected))
        self.assertEqual([box.code for box in boxes if not box.formula and not kz[box.code]], [])
