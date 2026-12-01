# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The rental fleet is property, plant and equipment: depreciated, and disposed of when lost.

Run with:
    ./fullfinity-server -c config.yaml test --module rental_asset
"""

from datetime import date, timedelta

from dateutil.relativedelta import relativedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now


class RentalAssetTest(TestCase):
    async def setUp(self):
        self.Asset = get_model("Asset")
        self.RentalOrder = get_model("RentalOrder")
        self.RentalOrderLine = get_model("RentalOrderLine")
        await set_param("rental_manage_warehouse_stock", "false")
        params_cache.invalidate(self.env.db_name)

        Product = get_model("Product")
        product = (await Product.create(
            # Not warehouse stock: the fleet is a pool of its own here (the warehouse case is
            # rental_asset_inventory's).
            name="Fleet Scissor Lift", is_rentable=True, sale_price=90.0, cost_price=1200.0,
            track_inventory=False,
        ))[0]
        await get_model("RentalPricing").create(product=product.id, period="Day", price=90.0)
        self.variant = await get_model("ProductVariant").filter(product=product.id).first()
        await self.variant.update(rental_quantity=2.0)
        self.variant = await get_model("ProductVariant").filter(id=self.variant.id).first()
        self.currency = await get_model("Currency").filter(name="USD").first()
        self.contact = (await get_model("Contact").create(name="Fleet Customer"))[0]

    async def _fleet(self):
        return await self.Asset.filter(rental_variant=self.variant.id).order_by("id ASC").all()

    async def _confirmed_fleet(self):
        await self.variant.action_register_fleet_assets()
        fleet = await self._fleet()
        for asset in fleet:
            # Bought two years ago, depreciated monthly over five years.
            await asset.update(
                acquisition_date=date.today() - relativedelta(months=24),
                method_number=60, method_period="Monthly",
            )
            await asset.action_confirm()
        return await self._fleet()

    async def test_registering_creates_one_asset_per_unit_at_cost(self):
        await self.variant.action_register_fleet_assets()
        fleet = await self._fleet()
        self.assertEqual(len(fleet), 2, "one asset per owned unit")
        Account = get_model("Account")
        company_id = fleet[0].company_id
        fixed = await Account.resolve_role("fixed_asset", company_id=company_id)
        accumulated = await Account.resolve_role("accumulated_depreciation", company_id=company_id)
        expense = await Account.resolve_role("depreciation_expense", company_id=company_id)
        for asset in fleet:
            self.assertEqual(asset.state, "Draft")
            self.assertEqual(asset.original_value, 1200.0)
            self.assertEqual(asset.asset_account_id, fixed.id)
            self.assertEqual(asset.depreciation_account_id, accumulated.id)
            self.assertEqual(asset.expense_account_id, expense.id)

        result = await self.variant.action_register_fleet_assets()
        self.assertEqual(result["type"], "notify", "every unit already has its asset")
        self.assertEqual(len(await self._fleet()), 2)
        variant = await get_model("ProductVariant").filter(id=self.variant.id).first()
        self.assertEqual(variant.fleet_asset_count, 2)

    async def test_the_fleet_depreciates_on_its_own(self):
        fleet = await self._confirmed_fleet()
        await self.Asset.cron_post_depreciation()

        JournalEntryLine = get_model("JournalEntryLine")
        for asset in fleet:
            asset = await self.Asset.filter(id=asset.id).prefetch_related("lines").first()
            posted = [l for l in asset.lines if l.state == "Posted"]
            self.assertEqual(len(posted), 24, "two years of monthly depreciation are due")
            self.assertAlmostEqual(asset.depreciated_value, 480.0, places=2)  # 1200 / 60 × 24
            self.assertAlmostEqual(asset.book_value, 720.0, places=2)
            legs = await JournalEntryLine.filter(entry=posted[0].journal_entry_id).all()
            by_account = {l.account_id: l for l in legs}
            self.assertGreater(by_account[asset.expense_account_id].debit, 0)
            self.assertGreater(by_account[asset.depreciation_account_id].credit, 0)

    async def test_a_unit_lost_on_rent_is_disposed_of_at_book_value(self):
        fleet = await self._confirmed_fleet()
        await self.Asset.cron_post_depreciation()

        start = utc_now().replace(microsecond=0) + timedelta(days=3)
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id,
            rental_start=start, rental_end=start + timedelta(days=2),
        ))[0]
        await self.RentalOrderLine.create(
            order=order.id, display_type="Product", product_variant=self.variant.id,
            quantity=1.0, description="Lift hire",
        )
        order = await self.RentalOrder.filter(id=order.id).first()
        await order.action_confirm()
        await (await self.RentalOrder.filter(id=order.id).first()).action_pickup()

        Wizard = get_model("RentalReturnWizard")
        wizard = await Wizard.new({"order": order.id}, ctx={"active_id": order.id})
        wizard.lines = (await Wizard._default_get({"active_id": order.id})).get("lines") or []
        for wl in wizard.lines:
            wl.return_condition = "Lost"
            wl.damage_charge = 900.0
        await wizard.action_confirm_return()

        oldest = await self.Asset.filter(id=fleet[0].id).first()
        self.assertEqual(oldest.state, "Closed")
        self.assertIsNotNone(oldest.disposal_entry_id)
        legs = await get_model("JournalEntryLine").filter(entry=oldest.disposal_entry_id).all()
        by_account = {l.account_id: l for l in legs}
        self.assertAlmostEqual(by_account[oldest.asset_account_id].credit, 1200.0, places=2,
                               msg="the cost comes off the books")
        self.assertAlmostEqual(by_account[oldest.depreciation_account_id].debit, 480.0, places=2)
        loss = [l for l in legs if l.account_id not in (oldest.asset_account_id, oldest.depreciation_account_id)]
        self.assertAlmostEqual(sum(l.debit - l.credit for l in loss), 720.0, places=2,
                               msg="the book value is the loss on disposal")

        self.assertEqual((await self.Asset.filter(id=fleet[1].id).first()).state, "Running",
                         "the unit that came back keeps depreciating")
        variant = await get_model("ProductVariant").filter(id=self.variant.id).first()
        self.assertEqual(variant.rental_quantity, 1.0, "the fleet shrank by the lost unit")
        self.assertEqual((await self.RentalOrder.filter(id=order.id).first()).state, "Returned")
