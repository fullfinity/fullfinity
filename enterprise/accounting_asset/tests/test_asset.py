# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import uuid
from datetime import date, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import company_today, get_model, UserError, ValidationError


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

        seq = await Sequence.create(identifier=f"asset_misc_{sfx}", prefix="MISC-", size=4, next_number=1)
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
            # The entry names its source, so a search of Journal Entries finds it.
            self.assertIn(asset.name, entry.reference or "")

    async def test_method_number_must_be_positive(self):
        with self.assertRaises(ValidationError):
            await self._asset(method_number=0)

    async def test_cannot_confirm_twice(self):
        asset = await self._asset()
        await asset.action_confirm()
        with self.assertRaises(UserError):
            await asset.action_confirm()


class TestAssetBoard(AssetTestBase):
    async def _amounts_and_dates(self, asset):
        Asset = get_model("Asset")
        asset = await Asset.filter(id=asset.id).prefetch_related("lines").first()
        lines = sorted(asset.lines, key=lambda l: l.sequence)
        return [l.amount for l in lines], [l.depreciation_date for l in lines]

    async def test_declining_factor_above_periods_never_goes_negative(self):
        # rate = 3 / 2 = 150%: the first period would take 1,500 of a 1,000 asset and the
        # second claw back -500.
        asset = await self._asset(method="Declining", declining_factor=3.0, method_number=2)
        await asset.action_compute_depreciation()
        amounts, _dates = await self._amounts_and_dates(asset)
        self.assertEqual(amounts, [1000.0])
        self.assertTrue(all(a >= 0 for a in amounts))

    async def test_month_end_acquisition_does_not_drift(self):
        asset = await self._asset(
            acquisition_date=date(2025, 12, 31), method_period="Monthly", method_number=4,
            original_value=400.0,
        )
        await asset.action_compute_depreciation()
        _amounts, dates = await self._amounts_and_dates(asset)
        self.assertEqual(
            dates, [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30)]
        )

    async def test_foreign_currency_depreciation_books_in_the_company_currency(self):
        Currency = get_model("Currency")
        eur = await Currency.filter(name="EUR").include_archived().first()
        if eur is None:
            eur = await Currency.create(name="EUR", symbol="€", rounding=0.01, active=True)
        else:
            await eur.update(active=True)
        await get_model("CurrencyRate").create(
            currency=eur.id, company=self.company.id, date=date(2019, 12, 1), rate=2.0
        )
        asset = await self._asset(
            acquisition_date=date(2020, 1, 1), currency=eur, original_value=1000.0, method_number=2
        )
        await asset.action_confirm()
        await asset.action_post_depreciation()
        lines = await get_model("JournalEntryLine").filter(
            account=self.accum.id, entry__state="Posted"
        ).all()
        self.assertEqual(round(sum(l.credit for l in lines), 2), 2000.0)  # 1,000 EUR at 2.0
        self.assertEqual(round(sum(l.amount_currency for l in lines), 2), -1000.0)


class TestAssetDisposal(AssetTestBase):
    async def _balance(self, account):
        """Debit-positive balance of an account over posted journal items."""
        lines = await get_model("JournalEntryLine").filter(
            account=account.id, entry__state="Posted"
        ).all()
        return round(sum(l.debit - l.credit for l in lines), 2)

    async def test_close_refuses_while_depreciation_is_unposted(self):
        asset = await self._asset()
        await asset.action_confirm()
        with self.assertRaises(UserError):
            await asset.action_close()

    async def test_sale_books_gain_and_clears_the_asset(self):
        Account = get_model("Account")
        receivable = await Account.create(name="Asset Sale Receivable", code=f"13-{uuid.uuid4().hex[:6]}", type="Current Assets")
        gain_loss = await Account.create(name="Disposal Gain/Loss", code=f"79-{uuid.uuid4().hex[:6]}", type="Other Income")
        # Five yearly periods from 2020: 2021–2025 all due, so the asset is fully posted
        # up to a 2023 disposal for the first three.
        asset = await self._asset(acquisition_date=date(2020, 1, 1), original_value=1000.0, method_number=5)
        await asset.action_confirm()
        await asset.update(
            disposal_date=date(2023, 6, 30), sale_proceeds=700.0,
            proceeds_account=receivable, gain_loss_account=gain_loss,
        )
        result = await asset.action_dispose()
        self.assertEqual(result["type"], "notify")

        Asset = get_model("Asset")
        asset = await Asset.filter(id=asset.id).prefetch_related("lines").first()
        self.assertEqual(asset.state, "Closed")
        self.assertIsNotNone(asset.disposal_entry_id)
        # Depreciation owed up to the disposal (2021, 2022, 2023) posted; the rest dropped.
        self.assertEqual(len(asset.lines), 3)
        self.assertTrue(all(l.state == "Posted" for l in asset.lines))

        # Accumulated depreciation 600, book value 400, sold for 700 → gain 300.
        self.assertEqual(await self._balance(self.accum), 0.0)
        self.assertEqual(await self._balance(receivable), 700.0)
        self.assertEqual(await self._balance(gain_loss), -300.0)
        # The asset leaves at cost (the acquisition was booked by the bill, outside this test).
        self.assertEqual(await self._balance(self.fixed), -1000.0)

        # On the cash flow statement the 300 gain is not operating cash: it is backed out of
        # profit. The 700 is still owed, so nothing has been received: no investing proceeds,
        # and the receivable is not an operating working-capital change either.
        wizard = await get_model("CashFlowStatementWizard").new({
            "company": self.company.id, "date_from": date(2023, 6, 30), "date_to": date(2023, 6, 30),
        })
        data = await wizard._get_report_data()
        self.assertAlmostEqual(data["disposal_gain_loss"], -300.0, places=2)
        self.assertFalse([i for i in data["investing_items"] if i["label"] == "Proceeds from Disposal of Assets"])
        self.assertAlmostEqual(data["total_working_capital_changes"], 0.0, places=2)
        self.assertAlmostEqual(data["net_change_in_cash"], 0.0, places=2)

    async def _receipt(self, on, account, amount):
        """The buyer's money entered from the bank against `account`, never matched."""
        entry = await get_model("JournalEntry").create(
            date=on, journal=self.journal, currency=self.usd, state="Draft"
        )
        await get_model("JournalEntryLine").create([
            dict(entry=entry.id, account=self.bank.id, debit=amount, credit=0.0, label="Receipt"),
            dict(entry=entry.id, account=account.id, debit=0.0, credit=amount, label="Receipt"),
        ])
        await entry.post()

    async def _cash_flow(self, date_from, date_to):
        wizard = await get_model("CashFlowStatementWizard").new({
            "company": self.company.id, "date_from": date_from, "date_to": date_to,
        })
        return await wizard._get_report_data()

    def _proceeds(self, data):
        return [i["amount"] for i in data["investing_items"] if i["label"] == "Proceeds from Disposal of Assets"]

    def _ties(self, data):
        self.assertAlmostEqual(
            data["opening_cash_balance"] + data["cash_from_operations"] + data["cash_from_investing"]
            + data["cash_from_financing"],
            data["closing_cash_balance"], places=2,
        )

    async def test_sale_paid_in_instalments_is_investing_cash_as_it_arrives(self):
        """Sold for 700 on credit on 30 June; the buyer pays 300 in July and 400 in August,
        entered from the bank against the proceeds account and never matched to the
        disposal. Each month shows its own instalment as investing cash and nothing in
        operating; the quarter shows the 700 once."""
        Account = get_model("Account")
        receivable = await Account.create(
            name="Asset Sale Receivable", code=f"13-{uuid.uuid4().hex[:6]}", type="Current Assets", reconcile=True,
        )
        gain_loss = await Account.create(name="Disposal Gain/Loss", code=f"79-{uuid.uuid4().hex[:6]}", type="Other Income")
        asset = await self._asset(acquisition_date=date(2020, 1, 1), original_value=1000.0, method_number=5)
        await asset.action_confirm()
        await asset.update(
            disposal_date=date(2023, 6, 30), sale_proceeds=700.0,
            proceeds_account=receivable, gain_loss_account=gain_loss,
        )
        await asset.action_dispose()
        await self._receipt(date(2023, 7, 14), receivable, 300.0)
        await self._receipt(date(2023, 8, 11), receivable, 400.0)

        june = await self._cash_flow(date(2023, 6, 1), date(2023, 6, 30))
        self.assertEqual(self._proceeds(june), [])
        self.assertAlmostEqual(june["disposal_gain_loss"], -300.0, places=2)
        self.assertAlmostEqual(june["cash_from_operations"], 0.0, places=2)
        self._ties(june)

        for month, amount in (((date(2023, 7, 1), date(2023, 7, 31)), 300.0), ((date(2023, 8, 1), date(2023, 8, 31)), 400.0)):
            data = await self._cash_flow(*month)
            self.assertEqual(self._proceeds(data), [amount])
            self.assertAlmostEqual(data["total_working_capital_changes"], 0.0, places=2)
            self.assertAlmostEqual(data["cash_from_operations"], 0.0, places=2)
            self.assertAlmostEqual(data["cash_from_investing"], amount, places=2)
            self._ties(data)

        quarter = await self._cash_flow(date(2023, 7, 1), date(2023, 9, 30))
        self.assertEqual(self._proceeds(quarter), [700.0])
        self.assertAlmostEqual(quarter["cash_from_operations"], 0.0, places=2)
        self._ties(quarter)

    async def test_scrapped_asset_whose_buyer_pays_into_the_gain_loss_account(self):
        """Disposed of with no proceeds recorded (a 600 loss), then 250 from a scrap dealer
        entered from the bank straight to the disposal gain/loss account: investing cash."""
        gain_loss = await get_model("Account").create(
            name="Disposal Gain/Loss", code=f"77-{uuid.uuid4().hex[:6]}", type="Other Income"
        )
        asset = await self._asset(acquisition_date=date(2020, 1, 1), original_value=1000.0, method_number=5)
        await asset.action_confirm()
        await asset.update(disposal_date=date(2022, 6, 30), gain_loss_account=gain_loss)
        await asset.action_dispose()
        await self._receipt(date(2022, 7, 20), gain_loss, 250.0)

        july = await self._cash_flow(date(2022, 7, 1), date(2022, 7, 31))
        self.assertEqual(self._proceeds(july), [250.0])
        self.assertAlmostEqual(july["disposal_gain_loss"], -250.0, places=2)
        self.assertAlmostEqual(july["cash_from_operations"], 0.0, places=2)
        self.assertAlmostEqual(july["cash_from_investing"], 250.0, places=2)
        self._ties(july)

    async def test_a_sale_to_the_trade_receivable_needs_a_buyer(self):
        """Proceeds booked to a trade receivable must name the buyer: every customer's
        payments land there, and only the buyer says whose settles the sale. With the buyer
        set, the proceeds line carries them, and on the cash flow statement another
        customer's unmatched payment stays operating while the buyer's is investing."""
        Account = get_model("Account")
        Contact = get_model("Contact")
        trade = await Account.create(
            name="Trade Receivable", code=f"12-{uuid.uuid4().hex[:6]}", type="Receivable", reconcile=True,
        )
        gain_loss = await Account.create(name="Disposal Gain/Loss", code=f"76-{uuid.uuid4().hex[:6]}", type="Other Income")
        asset = await self._asset(acquisition_date=date(2020, 1, 1), original_value=1000.0, method_number=5)
        await asset.action_confirm()
        await asset.update(
            disposal_date=date(2024, 6, 30), sale_proceeds=500.0,
            proceeds_account=trade, gain_loss_account=gain_loss,
        )
        with self.assertRaises(UserError) as refused:
            await asset.action_dispose()
        self.assertIn("Buyer", str(refused.exception))
        self.assertNotIn("buyer_id", str(refused.exception))
        asset = await get_model("Asset").filter(id=asset.id).first()
        self.assertEqual(asset.state, "Running")

        buyer = await Contact.create(name="Asset Buyer", is_customer=True)
        someone_else = await Contact.create(name="Other Customer", is_customer=True)
        await asset.update(buyer=buyer)
        await asset.action_dispose()
        asset = await get_model("Asset").filter(id=asset.id).first()
        proceeds_line = await get_model("JournalEntryLine").filter(
            entry=asset.disposal_entry_id, account=trade.id
        ).first()
        self.assertEqual(proceeds_line.contact_id, buyer.id)

        for contact, amount in ((someone_else, 120.0), (buyer, 500.0)):
            entry = await get_model("JournalEntry").create(
                date=date(2024, 7, 10), journal=self.journal, currency=self.usd, state="Draft"
            )
            await get_model("JournalEntryLine").create([
                dict(entry=entry.id, account=self.bank.id, debit=amount, credit=0.0, label="Receipt"),
                dict(entry=entry.id, account=trade.id, debit=0.0, credit=amount, label="Receipt", contact=contact.id),
            ])
            await entry.post()
        july = await self._cash_flow(date(2024, 7, 1), date(2024, 7, 31))
        self.assertEqual(self._proceeds(july), [500.0])
        self.assertAlmostEqual(july["cash_from_operations"], 120.0, places=2)
        self._ties(july)

    async def test_scrapping_books_the_book_value_as_a_loss(self):
        gain_loss = await get_model("Account").create(
            name="Disposal Loss", code=f"78-{uuid.uuid4().hex[:6]}", type="Other Income"
        )
        asset = await self._asset(acquisition_date=date(2020, 1, 1), original_value=1000.0, method_number=5)
        await asset.action_confirm()
        await asset.update(disposal_date=date(2022, 6, 30), gain_loss_account=gain_loss)
        await asset.action_dispose()
        # Two years depreciated (400), so 600 of book value is lost.
        self.assertEqual(await self._balance(gain_loss), 600.0)
        self.assertEqual(await self._balance(self.accum), 0.0)
        asset = await get_model("Asset").filter(id=asset.id).prefetch_related("disposal_entry").first()
        self.assertIn(asset.name, asset.disposal_entry.reference or "")


class TestAssetDatesAreTheCompanysDay(AssetTestBase):
    """Disposal and depreciation are dated by the asset's company's day, not the server's.
    `move_clock` moves only the company's clock, so a server-date read shows as a mismatch."""

    async def test_a_disposal_with_no_date_is_dated_the_companys_today(self):
        gain_loss = await get_model("Account").create(
            name="Disposal Loss", code=f"79-{uuid.uuid4().hex[:6]}", type="Other Income"
        )
        today = await company_today(self.company.id)
        asset = await self._asset(acquisition_date=today - timedelta(days=30), method_number=5)
        await asset.action_confirm()
        await asset.update(gain_loss_account=gain_loss)
        with self.move_clock(days=40):
            expected = await company_today(self.company.id)
            await asset.action_dispose()
        asset = await get_model("Asset").filter(id=asset.id).prefetch_related("disposal_entry").first()
        self.assertEqual(asset.disposal_date, expected)
        self.assertEqual(asset.disposal_entry.date, expected)

    async def test_depreciation_falls_due_on_the_companys_day(self):
        today = await company_today(self.company.id)
        # The first yearly line falls five days ahead of the company's today.
        asset = await self._asset(acquisition_date=today - timedelta(days=360), method_number=5)
        await asset.action_confirm()
        await asset.action_post_depreciation()
        asset = await get_model("Asset").filter(id=asset.id).prefetch_related("lines").first()
        self.assertEqual([l for l in asset.lines if l.state == "Posted"], [])
        with self.move_clock(days=10):
            await asset.action_post_depreciation()
        asset = await get_model("Asset").filter(id=asset.id).prefetch_related("lines").first()
        self.assertEqual(len([l for l in asset.lines if l.state == "Posted"]), 1)


class TestAssetsToggleWiring(AssetTestBase):
    async def test_toggle_field_and_module_registered(self):
        # The settings toggle lives on accounting's Configuration and targets this
        # module via `installs_app`; a live flip would uninstall the module mid-suite, so
        # we assert the wiring is present rather than exercising the (proven) path.
        Configuration = get_model("Configuration")
        self.assertIn("accounting_use_assets", Configuration._fields)
        self.assertEqual(
            Configuration._fields["accounting_use_assets"].installs_app, "accounting_asset"
        )

        Module = get_model("Module")
        module = await Module.filter(identifier="accounting_asset").first()
        self.assertIsNotNone(module)


class TestAssetInThreeDecimalCurrency(AssetTestBase):
    """A dinar asset's board is in fils (0.001), not cents. Rounded to two decimals, a cost of
    9,054.717 was depreciated as 9,054.72 — the asset ended 0.003 below zero, and its cost
    and accumulated depreciation never cleared against each other."""

    async def test_board_is_rounded_to_the_asset_currency(self):
        bhd = await get_model("Currency").filter(name="BHD").include_archived().first()
        asset = await self._asset(
            original_value=9054.717, salvage_value=100.125, method_number=36,
            method_period="Monthly", currency=bhd,
        )
        await asset.action_confirm()
        asset = await get_model("Asset").filter(id=asset.id).prefetch_related("lines").first()
        lines = sorted(asset.lines, key=lambda l: l.sequence)
        self.assertEqual(len(lines), 36)
        # 8,954.592 over 36 periods: 248.739 each (to the fils), the last takes the rest.
        self.assertEqual(round(lines[0].amount, 6), 248.739)
        self.assertEqual(round(lines[-1].amount, 6), round(8954.592 - 248.739 * 35, 3))
        self.assertEqual(round(sum(l.amount for l in lines), 6), 8954.592)
        self.assertEqual(round(lines[-1].remaining_value, 6), 100.125)
