"""
Australian BAS (GST) statutory-box reference data + Tax Return integration.

Installing l10n_au seeds the BAS GST boxes (owned by l10n_au) and maps the GST taxes
into them. The Tax Return resolves the boxes from the company's fiscal localization
(set by l10n_au's post_install hook).
"""

import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestAuBasData(TestCase):
    async def test_boxes_loaded(self):
        Module = get_model("Module")
        TaxReportBox = get_model("TaxReportBox")
        au = await Module.filter(identifier="l10n_au").first()
        boxes = await TaxReportBox.filter(localization=au.id).all()
        codes = sorted(b.code for b in boxes)
        self.assertEqual(codes, ["1A", "1B", "9", "G1", "G11"])

    async def test_tax_box_mappings(self):
        Tax = get_model("Tax")
        sale = await Tax.filter(identifier="au_gst_10").prefetch_related("tax_box", "base_box").first()
        self.assertEqual(sale.tax_box.code, "1A")  # GST on sales
        self.assertEqual(sale.base_box.code, "G1")  # total sales

        inp = await Tax.filter(identifier="au_input_gst_10").prefetch_related("tax_box", "base_box").first()
        self.assertEqual(inp.tax_box.code, "1B")  # GST on purchases
        self.assertEqual(inp.base_box.code, "G11")  # total purchases


class TestAuBasReport(TestCase):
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
        cls.au = await Module.filter(identifier="l10n_au").first()
        cls.company = await Company.create(name=f"AU Co {sfx}", currency=cls.usd.id)
        await CompanyConfig.set_value("fiscal_localization", cls.au.id, cls.company.id)

        cls.ar = await Account.create(name="AR", code=f"12-{sfx}", type="Receivable")
        cls.ap = await Account.create(name="AP", code=f"21-{sfx}", type="Payable")
        cls.rev = await Account.create(name="Rev", code=f"4-{sfx}", type="Income")
        cls.exp = await Account.create(name="Exp", code=f"6-{sfx}", type="Expense")
        cls.tax_acct = await Account.create(name="GST", code=f"23-{sfx}", type="Current Liability")

        seq = await Sequence.create(identifier=f"au_misc_{sfx}", prefix="MISC/", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.tax_acct.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )
        cls.sale_gst = await Tax.filter(identifier="au_gst_10").first()
        cls.input_gst = await Tax.filter(identifier="au_input_gst_10").first()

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
                label="GST",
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
                label="GST",
                tax=tax,
                tax_base=base,
            )
            await JournalEntryLine.create(entry=entry, account=self.ap, debit=0.0, credit=base + tax_amount, label="x")
        await entry.post()

    async def test_report_resolves_bas_boxes(self):
        # Sales 1000 / GST 100; purchases 500 / GST 50.
        await self._post(self.sale_gst, 1000.0, 100.0, sale=True)
        await self._post(self.input_gst, 500.0, 50.0, sale=False)

        TaxReturnWizard = get_model("TaxReturnWizard")
        wizard = await TaxReturnWizard.new(
            {
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 12, 31),
                "company": self.company.id,
            }
        )
        data = await wizard._get_report_data()

        self.assertEqual(data["statutory_label"], self.au.name)
        by_code = {b["code"]: b["value"] for b in data["statutory_boxes"]}
        self.assertAlmostEqual(by_code["G1"], 1000.0, places=2)  # total sales
        self.assertAlmostEqual(by_code["1A"], 100.0, places=2)  # GST on sales
        self.assertAlmostEqual(by_code["G11"], 500.0, places=2)  # total purchases
        self.assertAlmostEqual(by_code["1B"], 50.0, places=2)  # GST on purchases
        self.assertAlmostEqual(by_code["9"], 50.0, places=2)  # net = 1A - 1B
