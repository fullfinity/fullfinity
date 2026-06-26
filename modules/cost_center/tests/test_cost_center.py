import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class CostCenterTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        sfx = str(uuid.uuid4())[:6]
        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"CC Co {sfx}", currency=cls.usd.id)
        cls.expense = await Account.create(name="Rent", code=f"6-{sfx}", type="Expense")
        cls.bank = await Account.create(name="Bank", code=f"1-{sfx}", type="Bank and Cash")

        seq = await Sequence.create(identifier=f"cc_misc_{sfx}", prefix="MISC/", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.bank.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )

    async def _cost_center(self, name="Project"):
        return await get_model("CostCenter").create(
            name=name,
            code=f"CC-{uuid.uuid4().hex[:5]}",
            company=self.company,
            currency=self.usd,
        )

    async def _post(self, lines):
        """lines: list of (account, debit, credit, cost_center_or_None)."""
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        entry = await JournalEntry.create(
            date=date(2026, 1, 1),
            journal=self.journal.id,
            currency=self.usd.id,
            state="Draft",
        )
        for account, debit, credit, cc in lines:
            await JournalEntryLine.create(
                entry=entry,
                account=account,
                debit=debit,
                credit=credit,
                label="Test",
                cost_center=cc,
            )
        await entry.post()
        return entry


class TestCostCenter(CostCenterTestBase):
    async def test_posting_generates_cost_entry(self):
        cc = await self._cost_center("Project A")
        CostEntry = get_model("CostEntry")

        # Dr expense 100 (tagged), Cr bank 100 (untagged).
        await self._post(
            [
                (self.expense, 100.0, 0.0, cc),
                (self.bank, 0.0, 100.0, None),
            ]
        )

        entries = await CostEntry.filter(cost_center=cc.id).all()
        self.assertEqual(len(entries), 1)
        self.assertAlmostEqual(entries[0].amount, -100.0, places=2)  # cost (debit) → negative

        center = await get_model("CostCenter").filter(id=cc.id).first()
        await center.compute_balance()
        self.assertAlmostEqual(center.balance, -100.0, places=2)

    async def test_untagged_entry_generates_nothing(self):
        cc = await self._cost_center("Project B")
        CostEntry = get_model("CostEntry")

        await self._post(
            [
                (self.expense, 50.0, 0.0, None),
                (self.bank, 0.0, 50.0, None),
            ]
        )

        self.assertEqual(len(await CostEntry.filter(cost_center=cc.id).all()), 0)

    async def test_revenue_is_positive(self):
        cc = await self._cost_center("Project C")
        CostEntry = get_model("CostEntry")

        await self._post(
            [
                (self.bank, 200.0, 0.0, None),
                (self.expense, 0.0, 200.0, cc),  # credit on tagged line → revenue
            ]
        )

        entries = await CostEntry.filter(cost_center=cc.id).all()
        self.assertEqual(len(entries), 1)
        self.assertAlmostEqual(entries[0].amount, 200.0, places=2)


class TestCostCenterToggleWiring(CostCenterTestBase):
    async def test_module_and_bridge_field_present(self):
        Module = get_model("Module")
        self.assertIsNotNone(await Module.filter(identifier="cost_center").first())
        # JournalEntryLine gained the cost_center field via __inherit__.
        self.assertIn("cost_center", get_model("JournalEntryLine")._fields)
