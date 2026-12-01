# SPDX-License-Identifier: Apache-2.0
"""
German UStVA statutory-box reference data + Tax Return integration.

Installing l10n_de seeds the UStVA Kennzahlen (owned by l10n_de) and maps the MwSt /
Vorsteuer taxes into them. The Tax Return resolves the boxes from the company's fiscal
localization (set by l10n_de's post_install hook).
"""

import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestDeUstvaData(TestCase):
    async def test_boxes_loaded(self):
        Module = get_model("Module")
        TaxReportBox = get_model("TaxReportBox")
        de = await Module.filter(identifier="l10n_de").first()
        boxes = await TaxReportBox.filter(localization=de.id).all()
        codes = sorted(b.code for b in boxes)
        # Every Kennzahl of the USt 1 A 2026 that carries an amount, the form's three total
        # lines (Z37, Z45, Z48), and the parts 50a/50b that Kz 50 adds up.
        self.assertEqual(codes, sorted([
            "81", "81s", "86", "86s", "87", "35", "36", "77", "76", "80",
            "41", "44", "49", "43", "48",
            "91", "89", "89s", "93", "93s", "90", "95", "98", "94", "96",
            "46", "47", "73", "74", "84", "85",
            "42", "60", "21", "45", "Z37",
            "66", "61", "62", "67", "63", "59", "64", "Z45",
            "65", "69", "Z48", "39", "83",
            "50", "50a", "50b", "37",
        ]))

    async def test_tax_box_mappings(self):
        Tax = get_model("Tax")
        s19 = await Tax.filter(identifier="de_mwst_19").prefetch_related("tax_box", "base_box").first()
        self.assertEqual(s19.tax_box.code, "81s")  # USt 19%
        self.assertEqual(s19.base_box.code, "81")  # base 19%

        i19 = await Tax.filter(identifier="de_input_mwst_19").prefetch_related("tax_box").first()
        self.assertEqual(i19.tax_box.code, "66")  # Vorsteuer
        i7 = await Tax.filter(identifier="de_input_mwst_7").prefetch_related("tax_box").first()
        self.assertEqual(i7.tax_box.code, "66")  # Vorsteuer (same box)

    async def test_every_shipped_tax_reports_somewhere(self):
        """A tax that reaches no Kennzahl is a turnover the return silently leaves out."""
        Tax = get_model("Tax")
        taxes = await Tax.filter(identifier__startswith="de_").prefetch_related(
            "tax_box", "base_box", "self_assessed_box", "self_assessed_base_box"
        ).all()
        self.assertGreaterEqual(len(taxes), 53)
        silent = [
            t.identifier for t in taxes
            if not (t.tax_box or t.base_box or t.self_assessed_box or t.self_assessed_base_box)
        ]
        # A flat-rate farmer's own supplies at home (§ 24 Abs. 1 Satz 1 Nr. 1 and 3): the tax
        # charged is exactly cancelled by the flat-rate input tax, and the UStVA has no line
        # for them (only the annual return does).
        self.assertEqual(sorted(silent), ["de_mwst_24_nr1", "de_mwst_24_nr3"])


class TestDeUstvaReport(TestCase):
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
        cls.de = await Module.filter(identifier="l10n_de").first()
        cls.company = await Company.create(name=f"DE Co {sfx}", currency=cls.usd.id)
        await CompanyConfig.set_value("fiscal_localization", cls.de.id, cls.company.id)

        cls.ar = await Account.create(name="AR", code=f"12-{sfx}", type="Receivable")
        cls.ap = await Account.create(name="AP", code=f"21-{sfx}", type="Payable")
        cls.rev = await Account.create(name="Rev", code=f"4-{sfx}", type="Income")
        cls.exp = await Account.create(name="Exp", code=f"6-{sfx}", type="Expense")
        cls.tax_acct = await Account.create(name="USt", code=f"23-{sfx}", type="Current Liability")

        seq = await Sequence.create(identifier=f"de_misc_{sfx}", prefix="MISC-", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.tax_acct.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )
        cls.s19 = await Tax.filter(identifier="de_mwst_19").first()
        cls.s7 = await Tax.filter(identifier="de_mwst_7").first()
        cls.i19 = await Tax.filter(identifier="de_input_mwst_19").first()
        cls.i7 = await Tax.filter(identifier="de_input_mwst_7").first()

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
                label="USt",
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
                label="VSt",
                tax=tax,
                tax_base=base,
            )
            await JournalEntryLine.create(entry=entry, account=self.ap, debit=0.0, credit=base + tax_amount, label="x")
        await entry.post()

    async def test_report_resolves_ustva_boxes(self):
        # 19% sales 1000/190, 7% sales 500/35; 19% inputs 400/76, 7% inputs 100/7.
        await self._post(self.s19, 1000.0, 190.0, sale=True)
        await self._post(self.s7, 500.0, 35.0, sale=True)
        await self._post(self.i19, 400.0, 76.0, sale=False)
        await self._post(self.i7, 100.0, 7.0, sale=False)

        TaxReturnWizard = get_model("TaxReturnWizard")
        wizard = await TaxReturnWizard.new(
            {
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 12, 31),
                "company": self.company.id,
            }
        )
        data = await wizard._get_report_data()

        self.assertEqual(data["statutory_label"], self.de.name)
        by_code = {b["code"]: b["value"] for b in data["statutory_boxes"]}
        self.assertAlmostEqual(by_code["81"], 1000.0, places=2)  # base 19%
        self.assertAlmostEqual(by_code["81s"], 190.0, places=2)  # USt 19%
        self.assertAlmostEqual(by_code["86"], 500.0, places=2)  # base 7%
        self.assertAlmostEqual(by_code["86s"], 35.0, places=2)  # USt 7%
        self.assertAlmostEqual(by_code["66"], 83.0, places=2)  # Vorsteuer 76 + 7
        self.assertAlmostEqual(by_code["83"], 142.0, places=2)  # net = 190 + 35 - 83
