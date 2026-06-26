import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError


class AssetTestBase(TestCase):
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
        cls.company = await Company.create(name=f"Asset Co {sfx}", currency=cls.usd.id)
        cls.fixed = await Account.create(name="Equipment", code=f"15-{sfx}", type="Fixed Assets")
        cls.accum = await Account.create(name="Accum Depreciation", code=f"16-{sfx}", type="Fixed Assets")
        cls.expense = await Account.create(name="Depreciation Expense", code=f"6-{sfx}", type="Depreciation")
        cls.bank = await Account.create(name="Bank", code=f"1-{sfx}", type="Bank and Cash")

        seq = await Sequence.create(identifier=f"asset_misc_{sfx}", prefix="MISC/", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.bank.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )

    async def _asset(self, **kwargs):
        Asset = get_model("Asset")
        defaults = dict(
            name="Laptop",
            acquisition_date=date(2026, 1, 1),
            original_value=1000.0,
            salvage_value=0.0,
            method="Straight Line",
            method_number=5,
            method_period="Yearly",
            company=self.company,
            currency=self.usd,
            journal=self.journal,
            asset_account=self.fixed,
            depreciation_account=self.accum,
            expense_account=self.expense,
        )
        defaults.update(kwargs)
        return await Asset.create(**defaults)


class TestAssetDepreciation(AssetTestBase):
    async def test_confirm_builds_straight_line_board(self):
        asset = await self._asset(original_value=1000.0, method_number=5)
        await asset.action_confirm()

        Asset = get_model("Asset")
        asset = await Asset.filter(id=asset.id).prefetch_related("lines").first()
        self.assertEqual(asset.state, "Running")

        lines = sorted(asset.lines, key=lambda l: l.sequence)
        self.assertEqual(len(lines), 5)
        for line in lines:
            self.assertAlmostEqual(line.amount, 200.0, places=2)  # 1000 / 5
        self.assertAlmostEqual(lines[-1].cumulative_depreciation, 1000.0, places=2)
        self.assertAlmostEqual(lines[-1].remaining_value, 0.0, places=2)
        self.assertEqual(lines[0].depreciation_date, date(2027, 1, 1))  # +1 year

    async def test_salvage_value_excluded(self):
        asset = await self._asset(original_value=1000.0, salvage_value=100.0, method_number=3)
        await asset.action_confirm()

        Asset = get_model("Asset")
        asset = await Asset.filter(id=asset.id).prefetch_related("lines").first()
        total = round(sum(line.amount for line in asset.lines), 2)
        self.assertAlmostEqual(total, 900.0, places=2)  # depreciable = 1000 - 100

    async def test_post_depreciation_posts_balanced_gl_entries(self):
        # Acquisition far in the past so every line is due (<= today).
        asset = await self._asset(acquisition_date=date(2020, 1, 1), original_value=500.0, method_number=5)
        await asset.action_confirm()
        await asset.action_post_depreciation()

        Asset = get_model("Asset")
        JournalEntry = get_model("JournalEntry")
        asset = await Asset.filter(id=asset.id).prefetch_related("lines").first()
        posted = [line for line in asset.lines if line.state == "Posted"]
        self.assertEqual(len(posted), 5)

        await asset.compute_values()
        self.assertAlmostEqual(asset.book_value, 0.0, places=2)
        self.assertEqual(asset.state, "Closed")  # fully depreciated

        for line in posted:
            entry = await JournalEntry.filter(id=line.journal_entry_id).prefetch_related("lines").first()
            self.assertIsNotNone(entry)
            self.assertEqual(entry.state, "Posted")
            self.assertAlmostEqual(entry.total_debit, entry.total_credit, places=2)
            self.assertAlmostEqual(entry.total_debit, line.amount, places=2)  # Dr expense = depreciation

    async def test_method_number_must_be_positive(self):
        with self.assertRaises(ValidationError):
            await self._asset(method_number=0)

    async def test_cannot_confirm_twice(self):
        asset = await self._asset()
        await asset.action_confirm()
        with self.assertRaises(UserError):
            await asset.action_confirm()


class TestAssetsToggleWiring(AssetTestBase):
    async def test_toggle_field_and_module_registered(self):
        # The settings toggle lives on accounting's Configuration and targets this
        # module; a live flip would uninstall the module mid-suite, so we assert the
        # wiring is present rather than exercising the (proven) install/uninstall path.
        Configuration = get_model("Configuration")
        self.assertIn("accounting_use_assets", Configuration._fields)

        Module = get_model("Module")
        module = await Module.filter(identifier="accounting_asset").first()
        self.assertIsNotNone(module)
