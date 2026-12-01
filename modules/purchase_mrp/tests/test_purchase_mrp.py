# SPDX-License-Identifier: Apache-2.0
"""A bought component reaches the order that ordered it.

"To Order" means the units consumed are the ones raised for this order, so the demand is
left unreserved at confirm and the whole of it is procured. Nothing then handed those units
back when they arrived: the receipt hook in `purchase_inventory` is a no-op there, and
`sale_purchase` overrides it only for sale orders. The component stayed "On Order" with a
full shelf behind it, and producing failed for want of supply that had already been
delivered.
"""

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase


class PurchaseMrpTestBase(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Route = get_model("Route")
        ProductVendor = get_model("ProductVendor")

        self.currency = await Currency.filter(name="USD").first()
        if not self.currency:
            self.currency = (await Currency.create(name="USD", symbol="$", rounding=0.01))[0]
        self.company = (await Company.create(name="Buy-to-Order Co", currency=self.currency))[0]
        self.warehouse = (await Warehouse.create(
            name="BTO Warehouse", code="BTO", company=self.company
        ))[0]
        await self.warehouse.fetch_related("location_stock")

        self.vendor = (await Contact.create(name="BTO Vendor", is_vendor=True))[0]

        # The component: bought, and bought FOR the order that needs it.
        self.component = (await Product.create(
            name="Dedicated Component", track_inventory=True, purchase_allowed=True
        ))[0]
        self.component_variant = await ProductVariant.filter(
            product=self.component, active=True
        ).first()
        await ProductVendor.create(
            product=self.component.id, vendor=self.vendor.id, price=10.0, lead_time=1
        )
        buy_route = await Route.filter(code="BUY", route_type="Supply").first()
        self.assertIsNotNone(buy_route, "purchase ships a Buy supply route")
        await self.component.update(routes=[["set", [buy_route.id]]])
        await self.component.update(procurement_trigger="To Order")

        self.finished = (await Product.create(name="Assembled Thing", track_inventory=True))[0]
        self.finished_variant = await ProductVariant.filter(
            product=self.finished, active=True
        ).first()
        bom = (await Bom.create(product=self.finished, quantity=1.0))[0]
        await BomLine.create(bom=bom.id, component_variant=self.component_variant.id, quantity=1.0)
        self.bom = bom

    async def _confirmed_mo(self, quantity=1.0):
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = (await ManufacturingOrder.create(
            product_variant=self.finished_variant.id,
            bom=self.bom.id,
            quantity=quantity,
            warehouse=self.warehouse.id,
            currency=self.currency.id,
        ))[0]
        await mo.action_confirm()
        return await ManufacturingOrder.filter(id=mo.id).first()

    async def _procured_po(self, mo):
        PurchaseOrder = get_model("PurchaseOrder")
        return await PurchaseOrder.filter(manufacturing_order=mo.id).first()


class TestTheOrderIsStampedOnItsPurchase(PurchaseMrpTestBase):

    async def test_confirming_raises_a_purchase_that_names_the_order(self):
        """Without the stamp there is no way back from the receipt to the production."""
        mo = await self._confirmed_mo()
        po = await self._procured_po(mo)
        self.assertIsNotNone(
            po, "confirming an order with a To Order component should raise a purchase for it"
        )

    async def test_another_orders_purchase_is_not_reused(self):
        """Dedicated supply is dedicated: one order's units are not added to another's PO."""
        first = await self._confirmed_mo()
        second = await self._confirmed_mo()
        po_one = await self._procured_po(first)
        po_two = await self._procured_po(second)
        self.assertIsNotNone(po_one)
        self.assertIsNotNone(po_two)
        self.assertNotEqual(
            po_one.id, po_two.id, "two production runs shared one dedicated purchase order"
        )


class TestReceivingReleasesTheOrder(PurchaseMrpTestBase):

    async def _receive(self, po):
        Transfer = get_model("Transfer")
        await po.action_confirm()
        receipt = await Transfer.filter(purchase_order=po.id).first()
        if receipt is None:
            receipt = await Transfer.filter(origin=po.name).first()
        self.assertIsNotNone(receipt, "confirming the purchase should raise a receipt")
        for line in await get_model("TransferLine").filter(transfer=receipt.id).all():
            await line.update(done_qty=line.planned_qty or 0)
        await receipt.action_validate()
        return receipt

    async def test_the_component_is_held_for_the_order_that_bought_it(self):
        TransferPlan = get_model("TransferPlan")

        mo = await self._confirmed_mo()
        plan = await TransferPlan.filter(
            manufacturing_order=mo.id, product_variant=self.component_variant.id
        ).first()
        self.assertIsNotNone(plan)
        await plan.hydrate_calculated_fields(only_fields={"reserved_quantity"})
        self.assertEqual(
            plan.reserved_quantity or 0, 0, "a To Order component is not served from stock"
        )

        await self._receive(await self._procured_po(mo))

        plan = await TransferPlan.filter(id=plan.id).first()
        await plan.hydrate_calculated_fields(only_fields={"reserved_quantity"})
        self.assertGreater(
            plan.reserved_quantity or 0,
            0,
            "the goods arrived and nothing held them for the order that ordered them — the "
            "Components tab promises exactly this and production is refused without it",
        )

    async def test_the_orders_own_badge_catches_up(self):
        """The header must not still read "Partially Available" over an all-Available list.

        `ManufacturingOrder.availability` is STORED and depends on the transfer link, not
        on its reservations — so reserving changes nothing it watches. The Reserve button
        syncs it by hand; the automatic release, which is what a received purchase
        triggers, did not, and the badge kept saying what was true at confirm time.
        """
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._confirmed_mo()
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertNotEqual(
            mo.availability, "Available", "the component is still on order at this point"
        )

        await self._receive(await self._procured_po(mo))

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(
            mo.availability,
            "Available",
            "the component arrived and was held for this order, but the order's own badge "
            "still reads the state it had at confirm",
        )

    async def test_and_then_it_can_be_produced(self):
        """The whole point: the refusal must clear once the supply is actually in."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        ProduceWizard = get_model("ProduceWizard")

        mo = await self._confirmed_mo()
        await self._receive(await self._procured_po(mo))

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.action_start()
        wizard = await ProduceWizard.new({"manufacturing_order": mo.id, "quantity": 1.0})
        await wizard.action_produce()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")

    async def test_it_is_still_refused_before_the_goods_arrive(self):
        """The guard stays: dedicated supply that has not landed cannot be consumed."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        ProduceWizard = get_model("ProduceWizard")

        mo = await self._confirmed_mo()
        await mo.action_start()
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        wizard = await ProduceWizard.new({"manufacturing_order": mo.id, "quantity": 1.0})
        with self.assertRaises(UserError):
            await wizard.action_produce()


class TestATwoStepReceiptReachesTheOrder(PurchaseMrpTestBase):
    """A multi-step warehouse must not strand the goods between legs.

    A two-step receipt lands at Input and an internal transfer carries it to Stock. That
    second leg is re-exploded when the first validates — and for a DEDICATED component
    `_explode_plans` takes the no-reservation path, correctly, because asked at confirm
    time its supply has not arrived. Asked again after the predecessor delivered, the
    answer has changed: the goods standing at this leg's source ARE its supply. Nothing
    said so, so the receipt went Done and the internal transfer sat Waiting for good —
    Reserve is the speculative path, which a dedicated plan refuses by design.
    """

    async def _two_step_receipts(self):
        """Put the warehouse on a two-step inbound flow."""
        await self.warehouse.update(reception_steps="Two-Step")
        return await get_model("Warehouse").filter(id=self.warehouse.id).first()

    async def test_the_second_leg_is_released_by_the_first(self):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        await self._two_step_receipts()
        mo = await self._confirmed_mo()
        po = await self._procured_po(mo)
        self.assertIsNotNone(po)
        await po.action_confirm()

        receipt = await Transfer.filter(purchase_order=po.id, origin_transfer__isnull=True).first()
        self.assertIsNotNone(receipt, "a two-step inbound starts with a receipt leg")
        for line in await get_model("TransferLine").filter(transfer=receipt.id).all():
            await line.update(done_qty=line.planned_qty or 0)
        await receipt.action_validate()

        follower = await Transfer.filter(origin_transfer=receipt.id).first()
        if follower is None:
            self.skipTest("this warehouse preset does not raise a second inbound leg")

        plan = await TransferPlan.filter(transfer=follower.id).first()
        self.assertIsNotNone(plan)
        await plan.hydrate_calculated_fields(only_fields={"reserved_quantity"})
        self.assertGreater(
            plan.reserved_quantity or 0,
            0,
            "the first leg delivered and the second holds nothing — the goods are standing "
            "at its own source location and no button on it can move them",
        )
