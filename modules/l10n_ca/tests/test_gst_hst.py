"""
Canadian federal GST/HST return statutory-box reference data + Tax Return integration.

Installing l10n_ca seeds the GST/HST return boxes (owned by l10n_ca) and maps the GST
and HST taxes into them. PST/QST are provincial and deliberately NOT on the federal
return. The Tax Return resolves the boxes from the company's fiscal localization (set
by l10n_ca's post_install hook).
"""

import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestCaGstHstData(TestCase):
    async def test_boxes_loaded(self):
        Module = get_model("Module")
        TaxReportBox = get_model("TaxReportBox")
        ca = await Module.filter(identifier="l10n_ca").first()
        boxes = await TaxReportBox.filter(localization=ca.id).all()
        codes = sorted(b.code for b in boxes)
        self.assertEqual(codes, ["101", "103", "106", "109"])

    async def test_pst_qst_not_mapped(self):
        # PST/QST are provincial — they must NOT be on the federal GST/HST return.
        Tax = get_model("Tax")
        for ident in ("ca_pst_7", "ca_qst_9975", "ca_input_pst_7", "ca_input_qst_9975"):
            tax = await Tax.filter(identifier=ident).prefetch_related("tax_box", "base_box").first()
            self.assertIsNone(tax.tax_box)
            self.assertIsNone(tax.base_box)

    async def test_gst_hst_mapped(self):
        Tax = get_model("Tax")
        gst = await Tax.filter(identifier="ca_gst_5").prefetch_related("tax_box", "base_box").first()
        self.assertEqual(gst.tax_box.code, "103")
        self.assertEqual(gst.base_box.code, "101")
        itc = await Tax.filter(identifier="ca_input_hst_13").prefetch_related("tax_box").first()
        self.assertEqual(itc.tax_box.code, "106")


class TestCaGstHstReport(TestCase):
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
        cls.ca = await Module.filter(identifier="l10n_ca").first()
        cls.company = await Company.create(name=f"CA Co {sfx}", currency=cls.usd.id)
        await CompanyConfig.set_value("fiscal_localization", cls.ca.id, cls.company.id)

        cls.ar = await Account.create(name="AR", code=f"12-{sfx}", type="Receivable")
        cls.ap = await Account.create(name="AP", code=f"21-{sfx}", type="Payable")
        cls.rev = await Account.create(name="Rev", code=f"4-{sfx}", type="Income")
        cls.exp = await Account.create(name="Exp", code=f"6-{sfx}", type="Expense")
        cls.tax_acct = await Account.create(name="GST", code=f"23-{sfx}", type="Current Liability")

        seq = await Sequence.create(identifier=f"ca_misc_{sfx}", prefix="MISC/", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.tax_acct.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )
        cls.gst = await Tax.filter(identifier="ca_gst_5").first()
        cls.hst = await Tax.filter(identifier="ca_hst_13").first()
        cls.pst = await Tax.filter(identifier="ca_pst_7").first()
        cls.in_gst = await Tax.filter(identifier="ca_input_gst_5").first()
        cls.in_hst = await Tax.filter(identifier="ca_input_hst_13").first()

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

    async def test_report_resolves_federal_boxes_excluding_pst(self):
        # GST sale 1000/50, HST sale 1000/130, PST sale 500/35 (provincial, excluded);
        # input GST 400/20, input HST 200/26.
        await self._post(self.gst, 1000.0, 50.0, sale=True)
        await self._post(self.hst, 1000.0, 130.0, sale=True)
        await self._post(self.pst, 500.0, 35.0, sale=True)  # must NOT hit federal boxes
        await self._post(self.in_gst, 400.0, 20.0, sale=False)
        await self._post(self.in_hst, 200.0, 26.0, sale=False)

        TaxReturnWizard = get_model("TaxReturnWizard")
        wizard = await TaxReturnWizard.new(
            {
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 12, 31),
                "company": self.company.id,
            }
        )
        data = await wizard._get_report_data()

        self.assertEqual(data["statutory_label"], self.ca.name)
        by_code = {b["code"]: b["value"] for b in data["statutory_boxes"]}
        self.assertAlmostEqual(by_code["101"], 2000.0, places=2)  # GST+HST sales, NOT PST
        self.assertAlmostEqual(by_code["103"], 180.0, places=2)  # 50 + 130, NOT 35 PST
        self.assertAlmostEqual(by_code["106"], 46.0, places=2)  # ITCs 20 + 26
        self.assertAlmostEqual(by_code["109"], 134.0, places=2)  # net = 180 - 46
