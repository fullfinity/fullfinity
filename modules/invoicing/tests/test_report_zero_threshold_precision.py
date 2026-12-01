# SPDX-License-Identifier: Apache-2.0
"""The trial balance and general ledger judge "zero" at the company currency's precision.

Both dropped an account whose balance was under a fixed half-cent (0.005). In a dinar
company that is 4 fils — a real balance — so the trial balance left the account out and its
debits no longer equalled its credits, and the general ledger hid an account opening at 4
fils. A dinar has three decimals; "zero" is anything under half a fils.

Run:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_report_zero_threshold_precision
"""
import uuid
from datetime import date

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class TestReportZeroThresholdPrecision(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Account = get_model("Account")
        Currency = get_model("Currency")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        sfx = uuid.uuid4().hex[:6]
        cls.bhd = await Currency.filter(name="BHD").include_archived().first()
        if not cls.bhd.active:
            await cls.bhd.update(active=True)
        cls.company = await get_model("Company").create(name=f"Fils Books {sfx}", currency=cls.bhd.id)
        cls.cash = await Account.create(name="Cash", code=f"FB10-{sfx}", type="Bank and Cash")
        cls.accrued = await Account.create(name="Accrued", code=f"FB20-{sfx}", type="Current Liability")
        cls.capital = await Account.create(name="Capital", code=f"FB30-{sfx}", type="Equity")
        journal = await Journal.create(
            name=f"Fils Misc {sfx}", type="Miscellaneous", default_account=cls.cash.id,
            company=cls.company.id, currency=cls.bhd.id,
            numbering_sequence=(await Sequence.create(
                identifier=f"fils_misc_{sfx}", prefix=f"FB-{sfx}-", size=4, next_number=1
            )).id,
        )
        entry = await get_model("JournalEntry").create(
            date=date(2025, 3, 1), journal=journal.id, state="Draft", company=cls.company.id
        )
        await get_model("JournalEntryLine").create([
            {"entry": entry.id, "account": cls.cash.id, "debit": 1.004, "credit": 0.0, "label": "In"},
            {"entry": entry.id, "account": cls.capital.id, "debit": 0.0, "credit": 1.0, "label": "In"},
            {"entry": entry.id, "account": cls.accrued.id, "debit": 0.0, "credit": 0.004, "label": "In"},
        ])
        await entry.post()

    async def _data(self, model, **vals):
        with as_company(self.company.id):
            wizard = await get_model(model).new({"company": self.company.id, **vals})
            return await wizard._get_report_data()

    async def test_trial_balance_keeps_a_four_fils_account_and_balances(self):
        data = await self._data("TrialBalanceWizard", as_of_date=date(2025, 12, 31))
        codes = {row["account_code"]: row for row in data["accounts"]}
        self.assertIn(self.accrued.code, codes)
        self.assertEqual(codes[self.accrued.code]["credit"], 0.004)
        self.assertEqual(round(data["total_debit"] - data["total_credit"], 9), 0.0)
        self.assertTrue(data["is_balanced"])

    async def test_general_ledger_shows_an_account_opening_at_four_fils(self):
        data = await self._data(
            "GeneralLedgerWizard", date_from=date(2025, 6, 1), date_to=date(2025, 6, 30)
        )
        codes = {row["account_code"]: row for row in data["accounts"]}
        self.assertIn(self.accrued.code, codes)
        self.assertAlmostEqual(codes[self.accrued.code]["opening_balance"], -0.004, places=9)
