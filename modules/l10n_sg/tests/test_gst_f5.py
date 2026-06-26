"""
Singapore GST Form F5 statutory-box reference data + Tax Return integration.

Installing l10n_sg seeds the F5 box layout (owned by l10n_sg) and maps the SG GST
taxes into those boxes. The Tax Return resolves the boxes from the company's fiscal
localization (set by l10n_sg's post_install hook).
"""

import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestSgGstF5Data(TestCase):
    async def test_boxes_loaded(self):
        Module = get_model("Module")
        TaxReportBox = get_model("TaxReportBox")
        sg = await Module.filter(identifier="l10n_sg").first()
        boxes = await TaxReportBox.filter(localization=sg.id).all()
        codes = sorted(b.code for b in boxes)
        self.assertEqual(codes, ["1", "2", "3", "5", "6", "7", "8"])

    async def test_tax_box_mappings(self):
        Tax = get_model("Tax")
        sale = await Tax.filter(identifier="sg_gst_9").prefetch_related("tax_box", "base_box").first()
        self.assertEqual(sale.tax_box.code, "6")  # output tax due → Box 6
        self.assertEqual(sale.base_box.code, "1")  # standard-rated supplies → Box 1

        inp = await Tax.filter(identifier="sg_input_gst_9").prefetch_related("tax_box", "base_box").first()
        self.assertEqual(inp.tax_box.code, "7")  # input tax claimed → Box 7
        self.assertEqual(inp.base_box.code, "5")  # taxable purchases → Box 5


class TestSgGstF5Report(TestCase):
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
        cls.sg = await Module.filter(identifier="l10n_sg").first()
        cls.company = await Company.create(name=f"SG Co {sfx}", currency=cls.usd.id)
        await CompanyConfig.set_value("fiscal_localization", cls.sg.id, cls.company.id)

        cls.ar = await Account.create(name="AR", code=f"12-{sfx}", type="Receivable")
        cls.ap = await Account.create(name="AP", code=f"21-{sfx}", type="Payable")
        cls.rev = await Account.create(name="Rev", code=f"4-{sfx}", type="Income")
        cls.exp = await Account.create(name="Exp", code=f"6-{sfx}", type="Expense")
        cls.tax_acct = await Account.create(name="GST", code=f"23-{sfx}", type="Current Liability")

        seq = await Sequence.create(identifier=f"sg_misc_{sfx}", prefix="MISC/", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.tax_acct.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )
        cls.sale_gst = await Tax.filter(identifier="sg_gst_9").first()
        cls.input_gst = await Tax.filter(identifier="sg_input_gst_9").first()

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

    async def test_report_resolves_f5_boxes(self):
        # Standard-rated sales 1000 / output GST 90; taxable purchases 500 / input GST 45.
        await self._post(self.sale_gst, 1000.0, 90.0, sale=True)
        await self._post(self.input_gst, 500.0, 45.0, sale=False)

        TaxReturnWizard = get_model("TaxReturnWizard")
        wizard = await TaxReturnWizard.new(
            {
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 12, 31),
                "company": self.company.id,
            }
        )
        data = await wizard._get_report_data()

        self.assertEqual(data["statutory_label"], self.sg.name)
        by_code = {b["code"]: b["value"] for b in data["statutory_boxes"]}
        self.assertAlmostEqual(by_code["1"], 1000.0, places=2)  # standard-rated supplies
        self.assertAlmostEqual(by_code["6"], 90.0, places=2)  # output tax
        self.assertAlmostEqual(by_code["5"], 500.0, places=2)  # taxable purchases
        self.assertAlmostEqual(by_code["7"], 45.0, places=2)  # input tax
        self.assertAlmostEqual(by_code["8"], 45.0, places=2)  # net = B6 - B7
