# SPDX-License-Identifier: Apache-2.0
"""
French TVA return (CA3) statutory-box reference data + Tax Return integration.

Installing l10n_fr seeds the CA3 boxes (owned by l10n_fr) and maps the TVA taxes into
them. The Tax Return resolves the boxes from the company's fiscal localization (set by
l10n_fr's post_install hook).
"""

import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestFrCa3Data(TestCase):
    async def test_boxes_loaded(self):
        Module = get_model("Module")
        TaxReportBox = get_model("TaxReportBox")
        fr = await Module.filter(identifier="l10n_fr").first()
        boxes = await TaxReportBox.filter(localization=fr.id).all()
        codes = sorted(b.code for b in boxes)
        self.assertEqual(codes, sorted([
            "16", "20", "28", "A10", "A20", "A21", "A55", "T10", "T20", "T21", "T55",
            # Cross-border supplies and autoliquidated purchases.
            "17", "AAIC", "AAS", "EXP", "HC", "LIC", "PSI", "TAIC", "TAS",
        ]))

    async def test_tax_box_mappings(self):
        Tax = get_model("Tax")
        sale = await Tax.filter(identifier="fr_tva_20").prefetch_related("tax_box", "base_box").first()
        self.assertEqual(sale.tax_box.code, "T20")  # TVA collectée 20%
        self.assertEqual(sale.base_box.code, "A20")  # base HT 20%

        inp = await Tax.filter(identifier="fr_input_tva_20").prefetch_related("tax_box").first()
        self.assertEqual(inp.tax_box.code, "20")  # TVA déductible


class TestFrCa3Report(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Tax = get_model("Tax")
        Module = get_model("Module")
        CompanyConfig = get_model("CompanyConfig")

        sfx = str(uuid.uuid4())[:6]
        cls.usd = await Currency.filter(name="USD").first()
        cls.fr = await Module.filter(identifier="l10n_fr").first()
        cls.company = await Company.create(name=f"FR Co {sfx}", currency=cls.usd.id)
        await CompanyConfig.set_value("fiscal_localization", cls.fr.id, cls.company.id)

        cls.ar = await Account.create(name="AR", code=f"12-{sfx}", type="Receivable")
        cls.ap = await Account.create(name="AP", code=f"21-{sfx}", type="Payable")
        cls.rev = await Account.create(name="Rev", code=f"4-{sfx}", type="Income")
        cls.exp = await Account.create(name="Exp", code=f"6-{sfx}", type="Expense")
        cls.tax_acct = await Account.create(name="TVA", code=f"23-{sfx}", type="Current Liability")

        seq = await Sequence.create(identifier=f"fr_misc_{sfx}", prefix="MISC-", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.tax_acct.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )
        cls.s20 = await Tax.filter(identifier="fr_tva_20").first()
        cls.s10 = await Tax.filter(identifier="fr_tva_10").first()
        cls.i20 = await Tax.filter(identifier="fr_input_tva_20").first()
        cls.i10 = await Tax.filter(identifier="fr_input_tva_10").first()

    async def _post(self, tax, base, tax_amount, sale):
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        entry = await JournalEntry.create(
            date=date(2026, 3, 1),
            journal=self.journal.id,
            currency=self.usd.id,
            state="Draft",
        )
        if sale:
            await JournalEntryLine.create(entry=entry, account=self.ar, debit=base + tax_amount, credit=0.0, label="x")
            await JournalEntryLine.create(entry=entry, account=self.rev, debit=0.0, credit=base, label="x")
            await JournalEntryLine.create(
                entry=entry,
                account=self.tax_acct,
                debit=0.0,
                credit=tax_amount,
                label="TVA",
                tax=tax,
                tax_base=base,
            )
        else:
            await JournalEntryLine.create(entry=entry, account=self.exp, debit=base, credit=0.0, label="x")
            await JournalEntryLine.create(
                entry=entry,
                account=self.tax_acct,
                debit=tax_amount,
                credit=0.0,
                label="TVA",
                tax=tax,
                tax_base=base,
            )
            await JournalEntryLine.create(entry=entry, account=self.ap, debit=0.0, credit=base + tax_amount, label="x")
        await entry.post()

    async def test_report_resolves_ca3_boxes(self):
        # 20% sales 1000/200, 10% sales 500/50; 20% inputs 400/80, 10% inputs 200/20.
        await self._post(self.s20, 1000.0, 200.0, sale=True)
        await self._post(self.s10, 500.0, 50.0, sale=True)
        await self._post(self.i20, 400.0, 80.0, sale=False)
        await self._post(self.i10, 200.0, 20.0, sale=False)

        TaxReturnWizard = get_model("TaxReturnWizard")
        wizard = await TaxReturnWizard.new(
            {
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 12, 31),
                "company": self.company.id,
            }
        )
        data = await wizard._get_report_data()

        self.assertEqual(data["statutory_label"], self.fr.name)
        by_code = {b["code"]: b["value"] for b in data["statutory_boxes"]}
        self.assertAlmostEqual(by_code["A20"], 1000.0, places=2)  # base HT 20%
        self.assertAlmostEqual(by_code["T20"], 200.0, places=2)  # TVA collectée 20%
        self.assertAlmostEqual(by_code["A10"], 500.0, places=2)  # base HT 10%
        self.assertAlmostEqual(by_code["T10"], 50.0, places=2)  # TVA collectée 10%
        self.assertAlmostEqual(by_code["16"], 250.0, places=2)  # TVA brute = 200 + 50
        self.assertAlmostEqual(by_code["20"], 100.0, places=2)  # TVA déductible = 80 + 20
        self.assertAlmostEqual(by_code["28"], 150.0, places=2)  # nette due = 250 - 100
