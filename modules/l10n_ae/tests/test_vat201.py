"""
UAE VAT201 statutory-box reference data + Tax Return integration.

Installing l10n_ae seeds the VAT201 boxes (owned by l10n_ae) and maps the UAE VAT
taxes into them. The Tax Return resolves the boxes from the company's fiscal
localization (set by l10n_ae's post_install hook).
"""

import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestAeVat201Data(TestCase):
    async def test_boxes_loaded(self):
        Module = get_model("Module")
        TaxReportBox = get_model("TaxReportBox")
        ae = await Module.filter(identifier="l10n_ae").first()
        boxes = await TaxReportBox.filter(localization=ae.id).all()
        codes = sorted(b.code for b in boxes)
        self.assertEqual(codes, ["1", "14", "1V", "4", "5", "9", "9V"])

    async def test_tax_box_mappings(self):
        Tax = get_model("Tax")
        sale = await Tax.filter(identifier="ae_vat_5").prefetch_related("tax_box", "base_box").first()
        self.assertEqual(sale.tax_box.code, "1V")  # output VAT
        self.assertEqual(sale.base_box.code, "1")  # standard rated supplies

        inp = await Tax.filter(identifier="ae_input_vat_5").prefetch_related("tax_box", "base_box").first()
        self.assertEqual(inp.tax_box.code, "9V")  # recoverable VAT
        self.assertEqual(inp.base_box.code, "9")  # standard rated expenses


class TestAeVat201Report(TestCase):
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
        cls.ae = await Module.filter(identifier="l10n_ae").first()
        cls.company = await Company.create(name=f"AE Co {sfx}", currency=cls.usd.id)
        await CompanyConfig.set_value("fiscal_localization", cls.ae.id, cls.company.id)

        cls.ar = await Account.create(name="AR", code=f"12-{sfx}", type="Receivable")
        cls.ap = await Account.create(name="AP", code=f"21-{sfx}", type="Payable")
        cls.rev = await Account.create(name="Rev", code=f"4-{sfx}", type="Income")
        cls.exp = await Account.create(name="Exp", code=f"6-{sfx}", type="Expense")
        cls.tax_acct = await Account.create(name="VAT", code=f"23-{sfx}", type="Current Liability")

        seq = await Sequence.create(identifier=f"ae_misc_{sfx}", prefix="MISC/", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.tax_acct.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )
        cls.sale_vat = await Tax.filter(identifier="ae_vat_5").first()
        cls.input_vat = await Tax.filter(identifier="ae_input_vat_5").first()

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
                label="VAT",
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
                label="VAT",
                tax=tax,
                tax_base=base,
            )
            await JournalEntryLine.create(entry=entry, account=self.ap, debit=0.0, credit=base + tax_amount, label="x")
        await entry.post()

    async def test_report_resolves_vat201_boxes(self):
        # Standard rated supplies 1000 / output VAT 50; expenses 400 / recoverable VAT 20.
        await self._post(self.sale_vat, 1000.0, 50.0, sale=True)
        await self._post(self.input_vat, 400.0, 20.0, sale=False)

        TaxReturnWizard = get_model("TaxReturnWizard")
        wizard = await TaxReturnWizard.new(
            {
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 12, 31),
                "company": self.company.id,
            }
        )
        data = await wizard._get_report_data()

        self.assertEqual(data["statutory_label"], self.ae.name)
        by_code = {b["code"]: b["value"] for b in data["statutory_boxes"]}
        self.assertAlmostEqual(by_code["1"], 1000.0, places=2)  # standard rated supplies
        self.assertAlmostEqual(by_code["1V"], 50.0, places=2)  # output VAT
        self.assertAlmostEqual(by_code["9"], 400.0, places=2)  # standard rated expenses
        self.assertAlmostEqual(by_code["9V"], 20.0, places=2)  # recoverable VAT
        self.assertAlmostEqual(by_code["14"], 30.0, places=2)  # net = 1V - 9V
