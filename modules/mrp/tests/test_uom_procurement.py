# SPDX-License-Identifier: Apache-2.0
"""Make-to-order procurement for demand expressed in a different UoM than stock.

Stock is counted in the variant's UoM; demand can be raised in any compatible one. The
supply order that demand triggers is denominated in the PRODUCT's UoM, so the netting
that sizes it has to convert rather than subtract one unit from another. Getting that
wrong made a 10-dozen order for 120 units look covered by 10 units on the shelf: no MO
raised at all, and the delivery reporting itself satisfied.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k uom_procurement
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class UomProcurementBase(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        Location = get_model("Location")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Route = get_model("Route")

        self.company = await Company.create(name="UoM Procurement Co")
        self.warehouse = await Warehouse.create(
            name="UoM Proc WH", code="UOMP-WH", company=self.company
        )
        await self.warehouse.fetch_related("location_stock")
        self.stock_loc = self.warehouse.location_stock
        self.customer_loc = await Location.create(
            name="UoM Proc Customer", location_type="Customer"
        )

        units_category = await UoMCategory.filter(name="Units").first()
        self.unit_uom = await UoM.filter(identifier="uom_unit").first()
        self.dozen_uom = await UoM.create(
            name="Procurement Dozen",
            category=units_category,
            factor=12.0,
            is_base_uom=False,
            rounding=0.001,
        )

        self.delivery_type = await TransferType.create(
            name="UoM Proc Del",
            code="UOMP-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_loc,
            default_dest_location=self.customer_loc,
            reservation_policy="Strict",
        )

        # A raw part for the widget's BoM, stocked generously.
        self.raw = await Product.create(
            name="UoM Proc Raw", track_inventory=True, company=self.company, uom=self.unit_uom
        )
        self.raw_variant = await ProductVariant.filter(product=self.raw, active=True).first()
        await StockLevel.update_quantity(
            product_variant=self.raw_variant, location=self.stock_loc, quantity_change=10000
        )

        # The widget: stocked in UNITS, made in-house, made to order.
        self.widget = await Product.create(
            name="UoM Proc Widget",
            track_inventory=True,
            tracking="None",
            company=self.company,
            uom=self.unit_uom,
            procurement_trigger="To Stock",
        )
        self.widget_variant = await ProductVariant.filter(
            product=self.widget, active=True
        ).first()
        self.bom = await Bom.create(product=self.widget, quantity=1.0)
        await BomLine.create(bom=self.bom, component_variant=self.raw_variant, quantity=1.0)

        mfg_route = await Route.filter(code="MANUFACTURE", route_type="Supply").first()
        await self.widget.update(routes=[["set", [mfg_route.id]]])
        await self.widget.update(procurement_trigger="On Demand")

    async def _stock_widget(self, units):
        StockLevel = get_model("StockLevel")
        await StockLevel.update_quantity(
            product_variant=self.widget_variant,
            location=self.stock_loc,
            quantity_change=units,
        )

    async def _confirm_demand(self, qty, uom):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_loc,
            dest_location=self.customer_loc,
        )
        await TransferPlan.create(
            transfer=transfer, product_variant=self.widget_variant, quantity=qty, uom=uom
        )
        await transfer.action_confirm()
        return transfer

    async def _widget_mos(self):
        MO = get_model("ManufacturingOrder")
        return await MO.filter(product_variant=self.widget_variant.id).all()


class TestOnOrderProcurementAcrossUoms(UomProcurementBase):
    async def test_uom_procurement_empty_shelf_orders_the_whole_demand_in_stock_uom(self):
        """10 dozen wanted, nothing on hand → make 120 units (not 10)."""
        mos = None
        await self._confirm_demand(10, self.dozen_uom)

        mos = await self._widget_mos()
        self.assertEqual(len(mos), 1)
        await mos[0].fetch_related("uom")
        self.assertAlmostEqual(mos[0].quantity, 120.0, places=2)
        self.assertEqual(mos[0].uom.id, self.unit_uom.id, "the MO is denominated in stock UoM")

    async def test_uom_procurement_orders_only_the_converted_shortfall(self):
        """100 units on hand, 10 dozen (120 units) wanted → make the missing 20.

        The regression: 120 - 100 was computed as 10 - 10 = 0, so nothing was ordered.
        """
        await self._stock_widget(100)

        await self._confirm_demand(10, self.dozen_uom)

        mos = await self._widget_mos()
        self.assertEqual(len(mos), 1, "the uncovered 20 units must still be ordered")
        self.assertAlmostEqual(mos[0].quantity, 20.0, places=2)

    async def test_uom_procurement_full_shelf_orders_nothing(self):
        """200 units on hand covers 10 dozen outright → no MO.

        The other direction: netting must not over-order either, and 200 > 120.
        """
        await self._stock_widget(200)

        await self._confirm_demand(10, self.dozen_uom)

        self.assertEqual(await self._widget_mos(), [])

    async def test_uom_procurement_matches_the_same_demand_stated_in_units(self):
        """The unit the order happens to be written in cannot change what gets made."""
        await self._stock_widget(100)
        await self._confirm_demand(10, self.dozen_uom)
        in_dozens = [mo.quantity for mo in await self._widget_mos()]

        # Same physical demand, same shelf, stated in units instead.
        await self._stock_widget(100)  # replenish what the first order reserved
        await self._confirm_demand(120, self.unit_uom)
        all_mos = [mo.quantity for mo in await self._widget_mos()]

        self.assertEqual(len(all_mos), 2)
        in_units = [qty for qty in all_mos if qty not in in_dozens] or [all_mos[-1]]
        self.assertAlmostEqual(in_dozens[0], in_units[0], places=2)
