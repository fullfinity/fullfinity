"""
Shop-floor kiosk BFF tests.

The kiosk is pure UI over the existing work-order state machine, so these tests
assert the BFF reads the right shape and that its action wrappers drive the same
transitions the manual flow does (start/pause/resume/done, produce, scrap).

Run with:
    ./fullfinity-server -c config.yaml -db fullfinity test --module mrp_shopfloor
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model



class _ApiInvoker:
    """Invoke a transient BFF method the way /api/execute does — an in-memory
    instance passed positionally — so a cls-vs-self signature mismatch fails the
    test (a direct class-level call would silently tolerate a classmethod)."""

    def __init__(self, model_name):
        self._model_name = model_name

    def __getattr__(self, method):
        async def call(*args, **kwargs):
            model = get_model(self._model_name)
            instance = await model.new({})
            return await getattr(model, method)(instance, *args, **kwargs)
        return call


class TestShopfloor(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        BomOperation = get_model("BomOperation")
        WorkCenter = get_model("WorkCenter")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        StockLevel = get_model("StockLevel")
        Location = get_model("Location")
        Company = get_model("Company")
        Currency = get_model("Currency")

        self.currency = await Currency.filter(name="USD").first()
        if not self.currency:
            self.currency = await Currency.create(name="USD", symbol="$", rounding=0.01)
        self.company = await Company.create(name="SF Co", currency=self.currency)

        self.warehouse = await Warehouse.create(name="SF WH", code="SF-WH", company=self.company)
        await self.warehouse.fetch_related("location_stock", "location_production")
        self.stock_location = self.warehouse.location_stock
        self.production_location = self.warehouse.location_production

        self.scrap_location = await Location.filter(is_scrap=True).first()
        if not self.scrap_location:
            self.scrap_location = await Location.create(
                name="SF Scrap", location_type="Disposal", is_scrap=True, warehouse=self.warehouse,
            )

        self.internal_tt = await TransferType.filter(warehouse=self.warehouse, direction="Internal").first()
        if not self.internal_tt:
            self.internal_tt = await TransferType.create(
                name="SF Internal", code="SF-INT", direction="Internal", move_type="Internal",
                warehouse=self.warehouse,
                default_source_location=self.stock_location,
                default_dest_location=self.production_location,
            )

        self.component = await Product.create(name="SF Component", track_inventory=True, company=self.company)
        self.component_variant = await ProductVariant.filter(product=self.component, active=True).first()
        self.finished = await Product.create(name="SF Finished", track_inventory=True, company=self.company)
        self.finished_variant = await ProductVariant.filter(product=self.finished, active=True).first()

        self.work_center = await WorkCenter.create(
            name="SF Station", capacity=1.0, cost_per_hour=50.0, time_efficiency=100.0,
            company=self.company, currency=self.currency,
        )

        self.bom = await Bom.create(product=self.finished, quantity=1.0, type="Normal")
        await BomLine.create(bom=self.bom, component_variant=self.component_variant, quantity=1.0, sequence=10)
        self.operation = await BomOperation.create(
            bom=self.bom, name="Assemble", sequence=10, work_center=self.work_center,
            setup_time=1.0, duration_per_unit=1.0, cleanup_time=1.0,
        )

        await StockLevel.create(
            product_variant=self.component_variant, location=self.stock_location, quantity=100,
        )

        self.Shopfloor = _ApiInvoker("Shopfloor")

    async def _confirm_mo_get_wo(self, quantity=2.0):
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")
        mo = await ManufacturingOrder.create(
            product_variant=self.finished_variant, bom=self.bom, quantity=quantity,
            warehouse=self.warehouse, currency=self.currency,
        )
        await mo.action_confirm()
        wo = await WorkOrder.filter(manufacturing_order=mo.id, bom_operation=self.operation.id).first()
        return mo, wo

    async def test_work_centers_counts_open_work(self):
        """The chooser lists the work center with a count of its open work orders."""
        await self._confirm_mo_get_wo()
        centers = await self.Shopfloor.ui_work_centers()
        row = next((c for c in centers if c["id"] == self.work_center.id), None)
        self.assertIsNotNone(row)
        self.assertEqual(row["open_total"], 1)
        # A freshly confirmed MO leaves its first work order Pending (it becomes
        # Ready once any predecessor completes); the kiosk still surfaces it.
        self.assertEqual(row["pending"], 1)

    async def test_work_orders_shape(self):
        """The work-order list carries MO context and flags the final operation."""
        mo, wo = await self._confirm_mo_get_wo()
        rows = await self.Shopfloor.ui_work_orders(self.work_center.id)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], wo.id)
        self.assertEqual(row["state"], "Pending")
        self.assertEqual(row["mo_id"], mo.id)
        self.assertEqual(row["product"], "SF Finished")
        self.assertEqual(row["mo_quantity"], 2.0)
        self.assertTrue(row["is_last"])

    async def test_start_pause_resume_done(self):
        """The action wrappers drive the existing work-order state machine."""
        WorkOrder = get_model("WorkOrder")
        _, wo = await self._confirm_mo_get_wo()

        row = await self.Shopfloor.ui_start(wo.id)
        self.assertEqual(row["state"], "In Progress")
        self.assertTrue(row["is_working"])

        row = await self.Shopfloor.ui_pause(wo.id)
        self.assertEqual(row["state"], "Paused")
        self.assertFalse(row["is_working"])

        row = await self.Shopfloor.ui_resume(wo.id)
        self.assertEqual(row["state"], "In Progress")

        row = await self.Shopfloor.ui_done(wo.id)
        self.assertEqual(row["state"], "Done")
        fresh = await WorkOrder.filter(id=wo.id).first()
        self.assertEqual(fresh.state, "Done")

    async def test_produce_completes_mo(self):
        """ui_produce runs the produce wizard: components consumed, MO finished."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        StockLevel = get_model("StockLevel")
        mo, wo = await self._confirm_mo_get_wo(quantity=2.0)
        await self.Shopfloor.ui_start(wo.id)

        result = await self.Shopfloor.ui_produce(wo.id, quantity=2.0)
        self.assertTrue(result["ok"])

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
        self.assertEqual(mo.qty_produced, 2.0)

        finished_on_hand = await StockLevel.filter(
            product_variant=self.finished_variant, location=mo.dest_location,
        ).first()
        self.assertIsNotNone(finished_on_hand)
        self.assertEqual(finished_on_hand.quantity, 2.0)

    async def test_scrap_reduces_floor_stock(self):
        """ui_scrap validates a scrap order against the production location."""
        StockLevel = get_model("StockLevel")
        ScrapOrder = get_model("ScrapOrder")
        _, wo = await self._confirm_mo_get_wo()

        # Seed in-process (WIP) stock at the production location to scrap from.
        await StockLevel.create(
            product_variant=self.finished_variant, location=self.production_location, quantity=5,
        )

        result = await self.Shopfloor.ui_scrap(wo.id, quantity=2.0)
        self.assertTrue(result["ok"])

        scrap = await ScrapOrder.filter(name=result["scrap"]).first()
        self.assertIsNotNone(scrap)
        self.assertEqual(scrap.state, "Done")

        level = await StockLevel.filter(
            product_variant=self.finished_variant, location=self.production_location,
        ).first()
        self.assertEqual(level.quantity, 3.0)
