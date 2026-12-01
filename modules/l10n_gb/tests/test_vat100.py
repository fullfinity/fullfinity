# SPDX-License-Identifier: Apache-2.0
"""
UK VAT100 statutory-box reference data + Tax Return integration.

Installing l10n_gb seeds the VAT100 box layout (TaxReportBox rows owned by the
l10n_gb module) and maps the UK taxes into those boxes. These tests validate that
the data loads, the mappings are correct, and the Tax Return report resolves the
boxes from the company's selected fiscal localization (`fiscal_localization`) —
including the fallback when no localization is set.
"""

import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestUkVat100Data(TestCase):
    async def test_boxes_loaded(self):
        Module = get_model("Module")
        TaxReportBox = get_model("TaxReportBox")
        gb = await Module.filter(identifier="l10n_gb").first()
        boxes = await TaxReportBox.filter(localization=gb.id).all()
        codes = sorted(b.code for b in boxes)
        self.assertEqual(codes, ["1", "2", "3", "4", "5", "6", "7", "8", "9"])

    async def test_down_payment_account_seeded_and_resolvable(self):
        # First-time users shouldn't have to configure a down-payment account by hand: the
        # chart ships a "Customer Down Payments" liability and the flow resolves it by ROLE,
        # from Setup → Key Accounts, with nothing to fill in first.
        Account = get_model("Account")
        acct = await Account.filter(identifier="customer_down_payments").first()
        self.assertIsNotNone(acct)
        self.assertEqual(acct.type, "Current Liability")
        self.assertIsNotNone(
            await Account.resolve_role("customer_down_payments", required=False),
            "the role must resolve to the seeded account without any configuration",
        )

    async def test_tax_box_mappings(self):
        Tax = get_model("Tax")
        sale = await Tax.filter(identifier="uk_vat_20").prefetch_related("tax_box", "base_box").first()
        self.assertEqual(sale.tax_box.code, "1")  # output VAT → Box 1
        self.assertEqual(sale.base_box.code, "6")  # net sales → Box 6

        inp = await Tax.filter(identifier="uk_input_vat_20").prefetch_related("tax_box", "base_box").first()
        self.assertEqual(inp.tax_box.code, "4")  # input VAT → Box 4
        self.assertEqual(inp.base_box.code, "7")  # net purchases → Box 7


class TestUkVat100Report(TestCase):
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
        cls.gb = await Module.filter(identifier="l10n_gb").first()
        cls.company = await Company.create(name=f"GB Co {sfx}", currency=cls.usd.id)
        # Select l10n_gb as this company's fiscal localization (the per-company package).
        await CompanyConfig.set_value("fiscal_localization", cls.gb.id, cls.company.id)

        cls.ar = await Account.create(name="AR", code=f"12-{sfx}", type="Receivable")
        cls.ap = await Account.create(name="AP", code=f"21-{sfx}", type="Payable")
        cls.rev = await Account.create(name="Rev", code=f"4-{sfx}", type="Income")
        cls.exp = await Account.create(name="Exp", code=f"6-{sfx}", type="Expense")
        cls.tax_acct = await Account.create(name="VAT", code=f"23-{sfx}", type="Current Liability")

        seq = await Sequence.create(identifier=f"gb_misc_{sfx}", prefix="MISC-", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.tax_acct.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )
        cls.sale_vat = await Tax.filter(identifier="uk_vat_20").first()
        cls.input_vat = await Tax.filter(identifier="uk_input_vat_20").first()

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

    async def test_report_resolves_boxes_from_fiscal_localization(self):
        # Sales base 1000 / VAT 200; purchases base 500 / VAT 100.
        await self._post(self.sale_vat, 1000.0, 200.0, sale=True)
        await self._post(self.input_vat, 500.0, 100.0, sale=False)

        TaxReturnWizard = get_model("TaxReturnWizard")
        wizard = await TaxReturnWizard.new(
            {
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 12, 31),
                "company": self.company.id,
            }
        )
        data = await wizard._get_report_data()

        self.assertEqual(data["statutory_label"], self.gb.name)
        by_code = {b["code"]: b["value"] for b in data["statutory_boxes"]}
        self.assertAlmostEqual(by_code["1"], 200.0, places=2)  # output VAT
        self.assertAlmostEqual(by_code["6"], 1000.0, places=2)  # net sales
        self.assertAlmostEqual(by_code["4"], 100.0, places=2)  # input VAT
        self.assertAlmostEqual(by_code["7"], 500.0, places=2)  # net purchases
        self.assertAlmostEqual(by_code["2"], 0.0, places=2)  # NI/EU acquisitions (nil)
        self.assertAlmostEqual(by_code["3"], 200.0, places=2)  # total VAT due = B1 + B2
        self.assertAlmostEqual(by_code["5"], 100.0, places=2)  # net VAT = |Box3 - Box4|
        self.assertAlmostEqual(by_code["8"], 0.0, places=2)  # NI dispatches (nil)
        self.assertAlmostEqual(by_code["9"], 0.0, places=2)  # NI acquisitions (nil)

    async def test_unset_company_inherits_global_localization(self):
        # A company that never picked a fiscal localization in Settings (e.g. l10n_gb
        # was installed straight from Apps). The module's post_install hook records
        # l10n_gb as the global fiscal localization, so the company inherits it and the
        # VAT100 return still resolves instead of silently showing the generic return.
        #
        # Set the global explicitly here rather than relying on install order: in a full
        # suite every l10n_* module's post_install sets the global, so whichever installs
        # last would otherwise win and this would assert against the wrong localization.
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("fiscal_localization", self.gb.id)  # global (company=None)

        Company = get_model("Company")
        sfx = str(uuid.uuid4())[:6]
        no_loc = await Company.create(name=f"NC Co {sfx}", currency=self.usd.id)
        TaxReturnWizard = get_model("TaxReturnWizard")
        wizard = await TaxReturnWizard.new(
            {
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 12, 31),
                "company": no_loc.id,
            }
        )
        data = await wizard._get_report_data()
        self.assertEqual(data["statutory_label"], self.gb.name)
        # No posted entries for this company → the VAT100 boxes resolve but read zero.
        codes = sorted(b["code"] for b in data["statutory_boxes"])
        self.assertEqual(codes, ["1", "2", "3", "4", "5", "6", "7", "8", "9"])
