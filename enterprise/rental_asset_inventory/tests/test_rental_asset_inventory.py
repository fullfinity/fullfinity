# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A warehouse-tracked rental fleet carried as fixed assets: value on the asset, quantity in
the warehouse — the cost on the books exactly once.

Run with:
    ./fullfinity-server -c config.yaml test --module rental_asset_inventory
"""

from datetime import date

from dateutil.relativedelta import relativedelta

from fullfinity.engine.base import as_company, get_model, UserError, ValidationError

from fullfinity.modules.rental_inventory.tests.test_rental_inventory import LessorBooksBase


class FleetAssetsInWarehouseTest(LessorBooksBase):
    """Five generators received at 100 each into valued stock (500 on the books), then
    converted to a fleet of fixed assets."""

    async def setUp(self):
        await super().setUp()
        self.Asset = get_model("Asset")
        self.Account = get_model("Account")

    async def _register(self):
        with as_company(self.company.id):
            return await self.variant.action_register_fleet_assets()

    async def _fleet(self):
        return await self.Asset.filter(rental_variant=self.variant.id).order_by("id ASC").all()

    async def _quantity_only(self):
        await self.category.update(inventory_valuation="Quantity Only")

    async def _converted_fleet(self):
        await self._quantity_only()
        await self._register()
        return await self._fleet()

    async def _fixed_asset_account(self):
        return await self.Account.resolve_role("fixed_asset", company_id=self.company.id)

    async def test_a_valued_item_cannot_become_a_fleet_asset(self):
        with self.assertRaises(ValidationError) as caught:
            await self._register()
        self.assertIn("Quantity Only", str(caught.exception), "the message names the fix")
        self.assertEqual(await self._fleet(), [])
        self.assertEqual(await self._gl(self.valuation), 500.0, "nothing moved")

    async def test_converting_valued_stock_moves_the_value_exactly_once(self):
        before = len(await self._entries())
        fleet = await self._converted_fleet()

        self.assertEqual(len(fleet), 5, "one asset per unit in the warehouse")
        self.assertEqual([a.original_value for a in fleet], [100.0] * 5, "each at what it cost in stock")
        entries = await self._entries()
        self.assertEqual(len(entries), before + 1, "one reclassification entry")
        fixed = await self._fixed_asset_account()
        self.assertEqual(await self._gl(self.valuation), 0.0, "inventory gave the value up")
        self.assertEqual(await self._gl(fixed), 500.0, "fixed assets took it")
        self.assertEqual(await self._subledger(), (0.0, 0.0), "the stock pool carries nothing now")

        # The warehouse still knows where every unit is.
        levels = await self.StockLevel.filter(
            product_variant=self.variant.id, location=self.lessor_wh.location_stock.id
        ).all()
        self.assertEqual(sum(l.quantity for l in levels), 5.0)

        # Registering again finds nothing to convert and books nothing.
        result = await self._register()
        self.assertEqual(result["type"], "notify")
        self.assertEqual(len(await self._entries()), before + 1)
        self.assertEqual(await self._gl(fixed), 500.0)

    async def test_with_fleet_assets_rentals_post_nothing_and_a_loss_is_written_off_once(self):
        fleet = await self._converted_fleet()
        for asset in fleet:
            await asset.update(
                acquisition_date=date.today() - relativedelta(months=24),
                method_number=60, method_period="Monthly",
            )
            await asset.action_confirm()
        await self.Asset.cron_post_depreciation()
        depreciated = await self.Asset.filter(id=fleet[0].id).first()
        # 24 of 60 monthly slices of 100 (1.67 each — the last absorbs the rounding).
        self.assertAlmostEqual(depreciated.depreciated_value, 40.08, places=2)
        inventory_entries = len(await self._entries())

        order = await self._pickup(await self._lessor_order(2.0))
        self.assertEqual(order.state, "Picked Up")
        await self._return(order, qty=1.0)
        self.assertEqual(len(await self._entries()), inventory_entries, "pickup and return post nothing")
        self.assertEqual(await self._gl(self.cogs), 0.0)

        Wizard = get_model("RentalReturnWizard")
        order = await self._reload(order)
        wizard = await Wizard.new({"order": order.id}, ctx={"active_id": order.id})
        wizard.lines = (await Wizard._default_get({"active_id": order.id})).get("lines") or []
        for wl in wizard.lines:
            wl.return_condition = "Lost"
            wl.damage_charge = 150.0
        await wizard.action_confirm_return()

        # The stock side carries no value, so nothing is written off there.
        self.assertEqual(await self._gl(self.adjustment), 0.0, "no stock write-off")
        self.assertEqual(await self._gl(self.valuation), 0.0)
        oldest = await self.Asset.filter(id=fleet[0].id).first()
        self.assertEqual(oldest.state, "Closed", "the asset is what is disposed of")
        legs = await get_model("JournalEntryLine").filter(entry=oldest.disposal_entry_id).all()
        loss = [l for l in legs if l.account_id not in (oldest.asset_account_id, oldest.depreciation_account_id)]
        self.assertAlmostEqual(sum(l.debit - l.credit for l in loss), 59.92, places=2,
                               msg="the loss is the book value, booked once")
        self.assertEqual(
            await self.Asset.filter(rental_variant=self.variant.id, state="Closed").count(), 1,
            "exactly one unit disposed of",
        )
        # The warehouse lost the unit too — by quantity.
        on_hand = await self.StockLevel.filter(
            product_variant=self.variant.id, location__location_type="Storage",
            location__warehouse=self.lessor_wh.id,
        ).all()
        self.assertEqual(sum(l.quantity for l in on_hand), 4.0)

    async def test_a_fleet_category_cannot_go_back_to_valuing_its_stock(self):
        await self._converted_fleet()
        with self.assertRaises(UserError):
            await self.category.update(inventory_valuation="Automated")

    async def test_a_fleet_item_cannot_move_to_a_valued_category(self):
        await self._converted_fleet()
        valued = (await get_model("ProductCategory").create(name="Valued Goods", costing_method="FIFO"))[0]
        product = await get_model("Product").filter(id=self.variant.product_id).first()
        with self.assertRaises(UserError):
            await product.update(category=valued.id)

    async def test_a_lost_serial_disposes_of_its_own_asset(self):
        """A serial-tracked fleet: each asset is one serial, so the unit the customer keeps
        is the asset disposed of — not the oldest of the fleet."""
        await self._quantity_only()
        Lot = get_model("Lot")
        Transfer = get_model("Transfer")
        product = (await self.Product.create(
            name="Lease Compressor", is_rentable=True, track_inventory=True, tracking="Serial",
            sale_price=80.0, cost_price=100.0, category=self.category.id,
        ))[0]
        await self.RentalPricing.create(product=product.id, period="Day", price=80.0)
        variant = await self.ProductVariant.filter(product=product.id).first()
        serials = {}
        for name in ("CMP-A", "CMP-B", "CMP-C"):
            serials[name] = (await Lot.create(name=name, product=product.id, lot_type="Serial"))[0]
            await get_model("TransferMove").record(
                product_variant=variant, quantity=1, source_location=self.supplier,
                dest_location=self.lessor_wh.location_stock, move_type="Receipt",
                unit_cost=100.0, lot=serials[name],
            )
        with as_company(self.company.id):
            await variant.action_register_fleet_assets()
        fleet = await self.Asset.filter(rental_variant=variant.id).order_by("id ASC").all()
        self.assertEqual(
            sorted(asset.rental_lot_id for asset in fleet), sorted(lot.id for lot in serials.values()),
            "one asset per serial, each naming its unit",
        )
        for asset in fleet:
            await asset.update(acquisition_date=date.today(), method_number=60, method_period="Monthly")
            await asset.action_confirm()

        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id, company=self.company.id,
            rental_start=self.start, rental_end=self.end, warehouse=self.lessor_wh.id,
        ))[0]
        await self.RentalOrderLine.create(
            order=order.id, display_type="Product", product_variant=variant.id,
            quantity=2.0, description="Compressor hire",
        )
        order = await self._reload(order)
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        transfer = await Transfer.filter(rental_order=order.id, rental_event="Pickup").first()
        await transfer.fetch_related("lines")
        # Reservation suggests two serials; the operator sends out B and C.
        TransferLine = get_model("TransferLine")
        wanted = {serials["CMP-B"].id, serials["CMP-C"].id}
        line_ids = [line.id for line in transfer.lines]
        for line_id in line_ids:
            line = await TransferLine.filter(id=line_id).first()
            if line.lot_id not in wanted:
                held = set(
                    await TransferLine.filter(transfer=transfer.id).values_list("lot", flat=True).all()
                )
                await line.update(lot=next(lot_id for lot_id in sorted(wanted) if lot_id not in held))
        for line_id in line_ids:
            await (await TransferLine.filter(id=line_id).first()).update(done_qty=1)
        await (await Transfer.filter(id=transfer.id).first()).with_ctx(skip_validate_wizard=True).action_validate()
        order = await self._reload(order)
        self.assertEqual(order.state, "Picked Up")

        Wizard = get_model("RentalReturnWizard")
        wizard = await Wizard.new({"order": order.id}, ctx={"active_id": order.id})
        wizard.lines = (await Wizard._default_get({"active_id": order.id})).get("lines") or []
        for row in wizard.lines:
            if row.lot.name == "CMP-C":
                row.return_condition = "Lost"
        await wizard.action_confirm_return()

        by_serial = {
            asset.rental_lot_id: asset
            for asset in await self.Asset.filter(rental_variant=variant.id).all()
        }
        self.assertEqual(by_serial[serials["CMP-C"].id].state, "Closed", "the lost serial's asset")
        self.assertEqual(by_serial[serials["CMP-A"].id].state, "Running", "not the oldest")
        self.assertEqual(by_serial[serials["CMP-B"].id].state, "Running", "the returned one stays")
