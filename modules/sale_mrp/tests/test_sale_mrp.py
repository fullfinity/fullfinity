# SPDX-License-Identifier: Apache-2.0
"""
Tests for the sale_mrp bridge — make-to-order (On Demand + Manufacture) flow.

Focus: Part B of MTO procurement — pegging & release. When a sale order for an
On-Demand manufactured product is confirmed with no finished stock, the delivery
goes Waiting and a Manufacturing Order (linked back to the sale order) is raised.
Producing that MO must reserve the waiting delivery against the freshly-produced
stock, moving it to Ready.

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module sale_mrp
"""

from datetime import datetime

from fullfinity.engine.testing import TestCase, summary_rows
from fullfinity.engine.base import get_model


class TestSaleOrderManufactureRelease(TestCase):
    """SO → delivery (Waiting) + MO(sale_order) → produce → delivery reserved."""

    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        Currency = get_model("Currency")
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")
        StockLevel = get_model("StockLevel")

        self.currency = await Currency.filter(name="USD").first()
        if not self.currency:
            self.currency = await Currency.create(name="USD", symbol="$", rounding=0.01)

        self.company = await Company.create(name="SaleMrp Co", currency=self.currency)

        # Warehouse auto-creates stock + production locations.
        self.warehouse = await Warehouse.create(
            name="SaleMrp WH", code="SM-WH", company=self.company
        )
        await self.warehouse.fetch_related("location_stock")
        self.stock_loc = self.warehouse.location_stock

        # Component (kept in stock so the MO can be produced).
        self.comp_product = await Product.create(
            name="SM Component", track_inventory=True, company=self.company
        )
        self.comp_variant = await ProductVariant.filter(product=self.comp_product).first()
        await StockLevel.create(
            product_variant=self.comp_variant, location=self.stock_loc, quantity=1000
        )

        # Finished product — created To Stock so it saves, then switched to On
        # Order once a Manufacture supply route is attached.
        self.finished_product = await Product.create(
            name="SM Finished",
            track_inventory=True,
            procurement_trigger="To Stock",
            company=self.company,
            sale_price=100.0,
        )
        self.finished_variant = await ProductVariant.filter(product=self.finished_product).first()

        self.bom = await Bom.create(product=self.finished_product, quantity=1.0)
        await BomLine.create(bom=self.bom, component_variant=self.comp_variant, quantity=2.0, sequence=10)

        # Manufacture supply route (auto-confirm the MO so it is producible).
        self.mfg_route = await Route.create(
            name="SM Manufacture", code="SM-MFG", route_type="Supply",
            active=True, applies_to_product=True,
        )
        await self.finished_product.update(routes=[["set", [self.mfg_route.id]]])
        await RouteStep.create(
            route=self.mfg_route, sequence=10, name="Manufacture Step",
            action="Manufacture", auto_confirm=True,
        )
        await self.finished_product.update(procurement_trigger="On Demand")

    async def _confirm_order(self, qty, description=None):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")

        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=self.currency)
        contact = await Contact.create(name="SM Customer")

        order = await SaleOrder.create(
            contact=contact.id,
            pricelist=pricelist.id,
            warehouse=self.warehouse.id,
            company=self.company.id,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description=description or "SM Finished",
            product_variant=self.finished_variant.id,
            quantity=qty,
            unit_price=100.0,
        )
        await order.action_confirm()
        return order

    async def _deliveries_for(self, order):
        """The order's delivery transfers, resolved via the plan-level sale_line FK
        (works even for a fully-waiting delivery that has no TransferLines yet)."""
        Transfer = get_model("Transfer")
        SaleOrderLine = get_model("SaleOrderLine")
        lines = await SaleOrderLine.filter(order=order.id).prefetch_related("transfer_plans").all()
        ids = set()
        for line in lines:
            for plan in line.transfer_plans or []:
                if plan.transfer_id:
                    ids.add(plan.transfer_id)
        if not ids:
            return []
        return await Transfer.filter(id__in=list(ids)).all()

    async def _produce(self, mo, qty):
        ProduceWizard = get_model("ProduceWizard")
        wizard = await ProduceWizard.new({"manufacturing_order": mo.id, "quantity": qty})
        await wizard.action_produce()

    async def test_confirm_links_mo_to_sale_order_and_delivery_waits(self):
        """No finished stock → delivery Waiting, and the MO is linked to the SO."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        order = await self._confirm_order(qty=5)

        mos = await ManufacturingOrder.filter(origin=order.name).prefetch_related("sale_order").all()
        self.assertEqual(len(mos), 1, "one MO raised for the full unmet demand")
        self.assertEqual(mos[0].quantity, 5)
        await mos[0].fetch_related("sale_order")
        self.assertIsNotNone(mos[0].sale_order, "MO must be linked back to its sale order")
        self.assertEqual(mos[0].sale_order.id, order.id)

        deliveries = await self._deliveries_for(order)
        self.assertTrue(deliveries, "a delivery transfer exists")
        self.assertTrue(
            all(d.state == "Waiting" for d in deliveries),
            f"delivery should wait on production, got {[d.state for d in deliveries]}",
        )

    async def test_mo_carries_what_the_customer_asked_for(self):
        """The MO is a build instruction, and the instruction is on the sale line.

        The product names the catalogue entry and the components come from the BoM —
        neither can express "engrave it". Without this the shop floor builds a stock item
        and the finish the customer paid for is discovered at delivery, if at all.
        """
        ManufacturingOrder = get_model("ManufacturingOrder")

        order = await self._confirm_order(qty=5, description="ENGRAVED: Happy Birthday Bob")

        mo = (await ManufacturingOrder.filter(origin=order.name).all())[0]
        self.assertEqual(mo.description, "ENGRAVED: Happy Birthday Bob")

    async def test_producing_mo_reserves_the_waiting_delivery(self):
        """Producing the MO releases the delivery: Waiting → Ready."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        Transfer = get_model("Transfer")

        order = await self._confirm_order(qty=5)
        mo = (await ManufacturingOrder.filter(origin=order.name).all())[0]

        # Produce the full quantity → finished goods land in stock.
        await self._produce(mo, 5)

        deliveries = await self._deliveries_for(order)
        self.assertTrue(deliveries)
        for d in deliveries:
            fresh = await Transfer.filter(id=d.id).first()
            self.assertEqual(
                fresh.state, "Ready",
                f"delivery {fresh.name} should be Ready after MO production, got {fresh.state}",
            )

    async def test_line_stock_forecast_reflects_manufacturing_order(self):
        """The quote-line ETA folds in the MO's scheduled_end.

        Confirming an On-Demand manufactured line with no finished stock raises an
        MO but no incoming receipt transfer — so the base (transfer-only) resolver
        finds nothing and the date must come from the sale_mrp MO extension.
        """
        ManufacturingOrder = get_model("ManufacturingOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        order = await self._confirm_order(qty=5)
        mo = (await ManufacturingOrder.filter(origin=order.name).all())[0]
        self.assertIsNotNone(mo.scheduled_end, "MO must have a scheduled end to drive the ETA")
        expected = mo.scheduled_end.date() if isinstance(mo.scheduled_end, datetime) else mo.scheduled_end

        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        await line.hydrate_calculated_fields(only_fields={"stock_status", "stock_summary"})
        self.assertEqual(line.stock_status, "Out of Stock")
        self.assertEqual(summary_rows(line.stock_summary)["Expected"], expected.isoformat())


class TestManufacturedComponentsKeepTheirOwnProcurement(TestSaleOrderManufactureRelease):
    """A sale line's Procurement stops at the product it supplies.

    The instruction lands wherever the line's own product is actually supplied. For a
    manufactured product that is the MO raised for it — so the line is satisfied there, and
    the components it consumes follow their own settings (they live on the MO's picking
    chain and carry no sale line). A KIT is the case where it must travel further, because
    the bundle itself is never supplied at all: there the components ARE the line's supply.
    This pins the manufactured half, and guards against the demand link being extended down
    an MO chain by a variant-blind lookup.
    """

    async def test_the_component_resolves_on_its_own_setting(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        order = await self._confirm_order(qty=5)

        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        await line.update(procurement="To Order")

        mo = (await ManufacturingOrder.filter(origin=order.name).all())[0]
        await mo.fetch_related("component_transfer")
        picking = await Transfer.filter(id=mo.component_transfer_id).first()
        plans = await TransferPlan.filter(transfer=picking.id).all()
        self.assertTrue(plans, "the MO demands its components through a picking transfer")

        for plan in plans:
            await plan.fetch_related("product_variant", "product_variant__product")
            component = plan.product_variant.product
            self.assertEqual(
                await picking._plan_procurement_trigger(plan, component),
                "To Stock",
                "a component is supplied on its own Procurement, not the sale line's",
            )


class TestManufacturingFollowsAmendmentsAfterConfirmation(TestSaleOrderManufactureRelease):
    """A confirmed order that grows has to reach production too.

    Manufacturing is procured off the delivery's transfer plans rather than the sale line
    directly, so growing the open picking should re-dispatch the manufacture route. These
    pin that it actually does — the same demand-reaches-supply guarantee the warehouse
    and purchase sides now carry explicitly.
    """

    async def test_increase_raises_manufacturing_for_the_extra_demand(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        order = await self._confirm_order(qty=5)
        before = sum(
            mo.quantity or 0.0
            for mo in await ManufacturingOrder.filter(origin=order.name).all()
        )
        self.assertAlmostEqual(before, 5.0, places=2)

        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        await SaleOrderLine.update([line], quantity=8)

        after = sum(
            mo.quantity or 0.0
            for mo in await ManufacturingOrder.filter(origin=order.name).all()
        )
        self.assertAlmostEqual(
            after, 8.0, places=2,
            msg="the extra three units must be manufactured, not silently dropped",
        )

    async def test_line_added_after_confirmation_is_manufactured(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        order = await self._confirm_order(qty=5)

        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="SM Finished (added)",
            product_variant=self.finished_variant.id,
            quantity=2,
            unit_price=100.0,
        )

        total = sum(
            mo.quantity or 0.0
            for mo in await ManufacturingOrder.filter(origin=order.name).all()
        )
        self.assertAlmostEqual(
            total, 7.0, places=2,
            msg="a line added after confirmation must reach production",
        )
