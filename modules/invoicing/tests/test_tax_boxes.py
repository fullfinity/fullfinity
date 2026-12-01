# SPDX-License-Identifier: Apache-2.0
"""
Tests for the statutory tax-return box framework.

TaxReportBox lets a jurisdiction define numbered return boxes; taxes map their
amount/base into boxes; TaxReturnWizard.compute_box_report aggregates the period's
posted tax lines into those boxes (with derived/formula boxes like net VAT).
"""

import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestTaxReportBoxes(TestCase):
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
        TaxReportBox = get_model("TaxReportBox")

        sfx = str(uuid.uuid4())[:6]
        # A box layout belongs to a fiscal-localization module; reuse an installed
        # module row as the localization discriminator for this framework test.
        cls.localization = await Module.filter(identifier="invoicing").first()
        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"Box Co {sfx}", currency=cls.usd.id)
        cls.ar = await Account.create(name="AR", code=f"12-{sfx}", type="Receivable")
        cls.ap = await Account.create(name="AP", code=f"21-{sfx}", type="Payable")
        cls.rev = await Account.create(name="Rev", code=f"4-{sfx}", type="Income")
        cls.exp = await Account.create(name="Exp", code=f"6-{sfx}", type="Expense")
        cls.tax_acct = await Account.create(name="Tax", code=f"23-{sfx}", type="Current Liability")

        seq = await Sequence.create(identifier=f"box_misc_{sfx}", prefix="MISC-", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.tax_acct.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )

        # VAT100-style boxes: 1 output tax, 4 input tax, 5 net (=B1-B4), 6/7 bases.
        loc = cls.localization.id
        cls.box1 = await TaxReportBox.create(localization=loc, code="1", name="VAT due on sales", sequence=10)
        cls.box4 = await TaxReportBox.create(localization=loc, code="4", name="VAT reclaimed", sequence=40)
        cls.box5 = await TaxReportBox.create(localization=loc, code="5", name="Net VAT", sequence=50, formula="B1-B4")
        cls.box6 = await TaxReportBox.create(localization=loc, code="6", name="Total sales ex-VAT", sequence=60)
        cls.box7 = await TaxReportBox.create(localization=loc, code="7", name="Total purchases ex-VAT", sequence=70)

        cls.sale_vat = await Tax.create(
            name=f"S-VAT {sfx}",
            rate=20.0,
            computation_method="Exclusive",
            applies_on="Sale",
            tax_box=cls.box1,
            base_box=cls.box6,
        )
        cls.purchase_vat = await Tax.create(
            name=f"P-VAT {sfx}",
            rate=20.0,
            computation_method="Exclusive",
            applies_on="Purchase",
            tax_box=cls.box4,
            base_box=cls.box7,
        )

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
            # Dr AR (base+tax); Cr revenue (base); Cr tax (tax_amount, tagged).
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
            # Dr expense (base); Dr tax (tax_amount, tagged); Cr AP (base+tax).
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

    async def test_box_report_aggregates_and_computes_net(self):
        # Sales: base 1000, output VAT 200. Purchases: base 500, input VAT 100.
        await self._post(self.sale_vat, 1000.0, 200.0, sale=True)
        await self._post(self.purchase_vat, 500.0, 100.0, sale=False)

        TaxReturnWizard = get_model("TaxReturnWizard")
        wizard = await TaxReturnWizard.new(
            {
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 12, 31),
                "company": self.company.id,
            }
        )
        report = await wizard.compute_box_report(self.localization.id)
        by_code = {b["code"]: b["value"] for b in report}

        self.assertAlmostEqual(by_code["1"], 200.0, places=2)  # output tax
        self.assertAlmostEqual(by_code["6"], 1000.0, places=2)  # output base
        self.assertAlmostEqual(by_code["4"], 100.0, places=2)  # input tax
        self.assertAlmostEqual(by_code["7"], 500.0, places=2)  # input base
        self.assertAlmostEqual(by_code["5"], 100.0, places=2)  # net = B1 - B4

    async def test_no_localization_returns_empty(self):
        TaxReturnWizard = get_model("TaxReturnWizard")
        wizard = await TaxReturnWizard.new(
            {
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 12, 31),
                "company": self.company.id,
            }
        )
        self.assertEqual(await wizard.compute_box_report(None), [])

    async def test_whole_units_drop_the_fraction_or_round_to_the_nearest(self):
        """A whole-unit box reaches its whole number the way its authority does: dropping the
        fraction toward zero (the default — the UK, Australia) or rounding to the nearest, a
        half away from zero (Ireland). A box naming neither drops it, as every box did before
        the choice existed."""
        TaxReportBox = get_model("TaxReportBox")
        loc = self.localization.id
        # Output tax 200.49, sales base 1000.50, input tax 100.99, purchases base 500.75.
        await self._post(self.sale_vat, 1000.50, 200.49, sale=True)
        await self._post(self.purchase_vat, 500.75, 100.99, sale=False)
        cases = {
            # code: (formula, rounding)
            "D6": ("B6", None),                      # 1,000.50 → 1,000
            "N6": ("B6", "Round to Nearest"),        # a half goes up → 1,001
            "D1": ("B1", "Drop the Fraction"),       # 200.49 → 200
            "N1": ("B1", "Round to Nearest"),        # under a half → 200
            "N4": ("B4", "Round to Nearest"),        # 100.99 → 101
            "D4": ("B4", "Drop the Fraction"),       # → 100
            "NN": ("-B6", "Round to Nearest"),       # a negative half goes away from zero → -1,001
            "DN": ("-B6", "Drop the Fraction"),      # toward zero → -1,000
            "N7": ("B7", "Round to Nearest"),        # 500.75 → 501
        }
        for sequence, (code, (formula, rounding)) in enumerate(cases.items(), start=100):
            vals = {"localization": loc, "code": code, "name": code, "sequence": sequence,
                    "formula": formula, "whole_units": True}
            if rounding:
                vals["whole_units_rounding"] = rounding
            await TaxReportBox.create(**vals)
        wizard = await get_model("TaxReturnWizard").new(
            {"date_from": date(2026, 1, 1), "date_to": date(2026, 12, 31), "company": self.company.id}
        )
        by_code = {b["code"]: b["value"] for b in await wizard.compute_box_report(loc)}
        self.assertEqual(
            {code: by_code[code] for code in cases},
            {"D6": 1000.0, "N6": 1001.0, "D1": 200.0, "N1": 200.0, "N4": 101.0, "D4": 100.0,
             "NN": -1001.0, "DN": -1000.0, "N7": 501.0},
        )
        # The boxes the whole-unit ones read are reported to the cent.
        self.assertEqual((by_code["1"], by_code["6"]), (200.49, 1000.5))
