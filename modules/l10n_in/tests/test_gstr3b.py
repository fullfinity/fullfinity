"""
Indian GSTR-3B statutory-box reference data + Tax Return integration.

Installing l10n_in seeds the GSTR-3B boxes (owned by l10n_in) and maps the GST/IGST
taxes into them. Intra-state GST is reported as a combined Central+State (CGST+SGST)
figure; IGST is separate. The Tax Return resolves the boxes from the company's fiscal
localization (set by l10n_in's post_install hook).
"""

import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestInGstr3bData(TestCase):
    async def test_boxes_loaded(self):
        Module = get_model("Module")
        TaxReportBox = get_model("TaxReportBox")
        ind = await Module.filter(identifier="l10n_in").first()
        boxes = await TaxReportBox.filter(localization=ind.id).all()
        codes = sorted(b.code for b in boxes)
        self.assertEqual(codes, ["ITCC", "ITCI", "NET", "OUT", "OUTC", "OUTI"])

    async def test_tax_box_mappings(self):
        Tax = get_model("Tax")
        gst = await Tax.filter(identifier="india_gst_18").prefetch_related("tax_box", "base_box").first()
        self.assertEqual(gst.tax_box.code, "OUTC")  # intra-state CGST+SGST
        self.assertEqual(gst.base_box.code, "OUT")

        igst = await Tax.filter(identifier="india_igst_18").prefetch_related("tax_box", "base_box").first()
        self.assertEqual(igst.tax_box.code, "OUTI")  # inter-state IGST
        self.assertEqual(igst.base_box.code, "OUT")

        in_gst = await Tax.filter(identifier="india_input_gst_18").prefetch_related("tax_box").first()
        self.assertEqual(in_gst.tax_box.code, "ITCC")
        in_igst = await Tax.filter(identifier="india_input_igst_18").prefetch_related("tax_box").first()
        self.assertEqual(in_igst.tax_box.code, "ITCI")


class TestInGstr3bReport(TestCase):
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
        cls.ind = await Module.filter(identifier="l10n_in").first()
        cls.company = await Company.create(name=f"IN Co {sfx}", currency=cls.usd.id)
        await CompanyConfig.set_value("fiscal_localization", cls.ind.id, cls.company.id)

        cls.ar = await Account.create(name="AR", code=f"12-{sfx}", type="Receivable")
        cls.ap = await Account.create(name="AP", code=f"21-{sfx}", type="Payable")
        cls.rev = await Account.create(name="Rev", code=f"4-{sfx}", type="Income")
        cls.exp = await Account.create(name="Exp", code=f"6-{sfx}", type="Expense")
        cls.tax_acct = await Account.create(name="GST", code=f"23-{sfx}", type="Current Liability")

        seq = await Sequence.create(identifier=f"in_misc_{sfx}", prefix="MISC/", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.tax_acct.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )
        cls.gst = await Tax.filter(identifier="india_gst_18").first()
        cls.igst = await Tax.filter(identifier="india_igst_18").first()
        cls.in_gst = await Tax.filter(identifier="india_input_gst_18").first()
        cls.in_igst = await Tax.filter(identifier="india_input_igst_18").first()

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
                label="ITC",
                tax=tax,
                tax_base=base,
            )
            await JournalEntryLine.create(entry=entry, account=self.ap, debit=0.0, credit=base + tax_amount, label="x")
        await entry.post()

    async def test_report_resolves_gstr3b_boxes(self):
        # Intra-state sale 1000/180; inter-state sale 2000/360;
        # intra-state ITC 500/90; inter-state ITC 1000/180.
        await self._post(self.gst, 1000.0, 180.0, sale=True)
        await self._post(self.igst, 2000.0, 360.0, sale=True)
        await self._post(self.in_gst, 500.0, 90.0, sale=False)
        await self._post(self.in_igst, 1000.0, 180.0, sale=False)

        TaxReturnWizard = get_model("TaxReturnWizard")
        wizard = await TaxReturnWizard.new(
            {
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 12, 31),
                "company": self.company.id,
            }
        )
        data = await wizard._get_report_data()

        self.assertEqual(data["statutory_label"], self.ind.name)
        by_code = {b["code"]: b["value"] for b in data["statutory_boxes"]}
        self.assertAlmostEqual(by_code["OUT"], 3000.0, places=2)  # taxable value (1000 + 2000)
        self.assertAlmostEqual(by_code["OUTC"], 180.0, places=2)  # intra-state CGST+SGST
        self.assertAlmostEqual(by_code["OUTI"], 360.0, places=2)  # inter-state IGST
        self.assertAlmostEqual(by_code["ITCC"], 90.0, places=2)  # ITC CGST+SGST
        self.assertAlmostEqual(by_code["ITCI"], 180.0, places=2)  # ITC IGST
        self.assertAlmostEqual(by_code["NET"], 270.0, places=2)  # (360+180) - (180+90)
