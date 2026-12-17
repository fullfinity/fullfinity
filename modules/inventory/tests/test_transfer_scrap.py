# SPDX-License-Identifier: Apache-2.0
"""Scrapping goods found damaged on a transfer.

- The transfer offers Scrap only while its goods sit in one of our storage locations:
  being picked from one, or put into one.
- The scrap names the transfer, takes stock from where the transfer has the product, and
  can only be of something the transfer moves.
- A unit the transfer itself holds reserved can be scrapped: its hold gives way by just
  what the free stock beside it cannot cover, and the transfer then looks for replacements.
  It used to be refused outright ("reserved for other documents"). Another document's hold
  still stands.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k test_transfer_scrap
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import name_search_ctx
from fullfinity.engine.exceptions import UserError


class TestTransferScrap(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        company = await get_model("Company").create(name="TS Co")
        self.stock = await Location.create(name="TS Stock", location_type="Storage")
        self.shelf = await Location.create(name="TS Shelf", location_type="Storage")
        self.customer = await Location.create(name="TS Customer", location_type="Customer")
        self.vendor = await Location.create(name="TS Vendor", location_type="Supplier")
        self.warehouse = await Warehouse.create(name="TS Warehouse", code="TS-WH", company=company)

        def kind(name, code, direction, move_type, src, dst):
            return TransferType.create(
                name=name, code=code, direction=direction, move_type=move_type,
                warehouse=self.warehouse, default_source_location=src,
                default_dest_location=dst, reservation_policy="Partial",
            )

        self.delivery_type = await kind("TS Out", "TS-OUT", "Outbound", "Delivery", self.stock, self.customer)
        self.internal_type = await kind("TS Int", "TS-INT", "Internal", "Internal", self.stock, self.shelf)
        self.receipt_type = await kind("TS In", "TS-IN", "Inbound", "Receipt", self.vendor, self.stock)

        self.product = await Product.create(name="TS Vase", track_inventory=True, tracking="None")
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.other = await Product.create(name="TS Stranger", track_inventory=True, tracking="None")
        self.other_variant = await ProductVariant.filter(product=self.other).first()

    async def _stock(self, quantity, variant=None):
        await get_model("StockLevel").update_quantity(
            product_variant=variant or self.variant, location=self.stock, quantity_change=quantity,
        )

    async def _on_hand(self, location=None):
        return await get_model("StockLevel").get_loose_quantity(self.variant, location or self.stock)

    async def _transfer(self, kind, quantity, src, dst, confirm=True):
        Transfer = get_model("Transfer")
        transfer = await Transfer.create(
            transfer_type=kind, warehouse=self.warehouse, source_location=src, dest_location=dst,
        )
        await get_model("TransferPlan").create(
            transfer=transfer, product_variant=self.variant, quantity=quantity,
        )
        if confirm:
            await transfer.action_confirm()
        return await Transfer.filter(id=transfer.id).get()

    async def _scrap(self, transfer, quantity=1, **vals):
        scrap = (await get_model("ScrapOrder").create(
            transfer=transfer.id, product_variant=self.variant.id, quantity=quantity, **vals,
        ))[0]
        return scrap

    async def _held(self, transfer):
        lines = await get_model("TransferLine").filter(transfer=transfer.id).prefetch_related("reservation").all()
        held = sum(
            line.planned_qty for line in lines
            if line.reservation and line.reservation.state in ("Reserved", "Partially Consumed")
        )
        return held, sum(line.planned_qty for line in lines)

    async def test_a_unit_the_delivery_holds_can_be_scrapped_from_it(self):
        """All three on hand are held by the delivery: scrapping one used to be refused as
        'reserved for other documents'. Now the delivery lets go of that one and keeps two;
        the third goes back to its demand, which still asks for it."""
        await self._stock(3)
        delivery = await self._transfer(self.delivery_type, 3, self.stock, self.customer)
        self.assertEqual(await self._held(delivery), (3, 3))

        scrap = await self._scrap(delivery)
        self.assertEqual(scrap.source_location_id, self.stock.id)
        await scrap.action_validate()

        self.assertAlmostEqual(await self._on_hand(), 2.0)
        delivery = await get_model("Transfer").filter(id=delivery.id).get()
        self.assertEqual(await self._held(delivery), (2, 2))
        plan = await get_model("TransferPlan").filter(transfer=delivery.id).get()
        self.assertEqual(plan.quantity, 3)
        self.assertEqual(delivery.state, "Ready")
        self.assertFalse(delivery.is_fully_reserved)
        self.assertEqual(delivery.scrap_count, 1)

    async def test_free_stock_beside_the_hold_is_taken_first(self):
        """With spare stock on the shelf the delivery's hold is untouched."""
        await self._stock(5)
        delivery = await self._transfer(self.delivery_type, 3, self.stock, self.customer)
        await (await self._scrap(delivery, quantity=2)).action_validate()
        self.assertAlmostEqual(await self._on_hand(), 3.0)
        delivery = await get_model("Transfer").filter(id=delivery.id).get()
        self.assertEqual(await self._held(delivery), (3, 3))
        self.assertTrue(delivery.is_fully_reserved)

    async def test_the_delivery_reserves_a_replacement_from_free_stock(self):
        """A delivery that let go of a scrapped unit takes a replacement from free stock in
        its source — once the damaged unit is gone, so never the damaged unit itself."""
        bin_ = await get_model("Location").create(name="TS Bin", location_type="Storage", parent=self.stock)
        await self._stock(3)
        delivery = await self._transfer(self.delivery_type, 3, self.stock, self.customer)
        # One more unit is put away in a bin of the same stock after the delivery reserved.
        await get_model("StockLevel").update_quantity(
            product_variant=self.variant, location=bin_, quantity_change=1,
        )
        await (await self._scrap(delivery)).action_validate()

        self.assertAlmostEqual(await self._on_hand(), 2.0)
        delivery = await get_model("Transfer").filter(id=delivery.id).get()
        self.assertEqual(await self._held(delivery), (3, 3))
        self.assertTrue(delivery.is_fully_reserved)

    async def test_another_documents_hold_still_stands(self):
        """A scrap raised on one transfer cannot take what a different one holds."""
        await self._stock(2)
        holder = await self._transfer(self.delivery_type, 2, self.stock, self.customer)
        bystander = await self._transfer(self.internal_type, 1, self.stock, self.shelf, confirm=False)
        with self.assertRaises(UserError):
            await (await self._scrap(bystander)).action_validate()
        self.assertEqual(await self._held(holder), (2, 2))

    async def test_a_done_transfer_scraps_from_where_it_put_the_goods(self):
        await self._stock(4)
        move = await self._transfer(self.internal_type, 4, self.stock, self.shelf)
        for line in await get_model("TransferLine").filter(transfer=move.id).all():
            await line.update(done_qty=line.planned_qty)
        await move.action_validate()
        move = await get_model("Transfer").filter(id=move.id).get()
        self.assertEqual(move.state, "Done")
        self.assertTrue(move.can_scrap)

        result = await move.action_scrap()
        self.assertEqual(result["record_id"], "new")
        self.assertEqual(result["ctx"]["default_transfer"], move.id)
        self.assertEqual(result["ctx"]["default_source_location"], self.shelf.id)
        self.assertEqual(result["ctx"]["default_product_variant"], self.variant.id)

        scrap = await self._scrap(move)
        self.assertEqual(scrap.source_location_id, self.shelf.id)
        await scrap.action_validate()
        self.assertAlmostEqual(await self._on_hand(self.shelf), 3.0)

    async def test_scrap_is_offered_only_where_the_goods_are_ours(self):
        """Not on a draft, not on a receipt still with the vendor, not on a delivery that has
        reached the customer."""
        await self._stock(2)
        draft = await self._transfer(self.delivery_type, 1, self.stock, self.customer, confirm=False)
        self.assertFalse(draft.can_scrap)
        with self.assertRaises(UserError):
            await draft.action_scrap()

        receipt = await self._transfer(self.receipt_type, 1, self.vendor, self.stock)
        self.assertEqual(receipt.state, "Ready")
        self.assertFalse(receipt.can_scrap)

        delivery = await self._transfer(self.delivery_type, 1, self.stock, self.customer)
        self.assertTrue(delivery.can_scrap)
        for line in await get_model("TransferLine").filter(transfer=delivery.id).all():
            await line.update(done_qty=line.planned_qty)
        await delivery.action_validate()
        delivery = await get_model("Transfer").filter(id=delivery.id).get()
        self.assertFalse(delivery.can_scrap)

    async def test_a_scrap_on_a_transfer_is_of_what_it_moves(self):
        await self._stock(2)
        await self._stock(2, variant=self.other_variant)
        delivery = await self._transfer(self.delivery_type, 1, self.stock, self.customer)
        with self.assertRaises(UserError):
            await get_model("ScrapOrder").create(
                transfer=delivery.id, product_variant=self.other_variant.id, quantity=1,
            )

        token = name_search_ctx.set({"transfer_products": delivery.id})
        try:
            offered = await get_model("ProductVariant").name_search(term="TS ", limit=20)
        finally:
            name_search_ctx.reset(token)
        offered_ids = {v.id for v in offered}
        self.assertIn(self.variant.id, offered_ids)
        self.assertNotIn(self.other_variant.id, offered_ids)
