"""
Tests for landed costs (LandedCost).

Validating a landed cost distributes the extra cost across a receipt's incoming
valuation layers and posts value-only Adjustment CostLayers, raising the on-hand
valuation by exactly the landed amount.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory -k test_landed_cost
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class LandedCostTestBase(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")
        Currency = get_model("Currency")

        self.company = await Company.create(name="LC Test Co")
        self.currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
        self.src = await Location.create(name="LC Supplier", location_type="Supplier")
        self.dest = await Location.create(name="LC Stock", location_type="Storage")
        self.warehouse = await Warehouse.create(name="LC WH", code="LC-WH", company=self.company)
        self.transfer_type = await TransferType.create(
            name="LC Receipts",
            code="LC-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.src,
            default_dest_location=self.dest,
        )
        self.product_a = await Product.create(name="LC Product A", track_inventory=True, tracking="None")
        self.variant_a = await ProductVariant.filter(product=self.product_a).first()
        self.product_b = await Product.create(name="LC Product B", track_inventory=True, tracking="None")
        self.variant_b = await ProductVariant.filter(product=self.product_b).first()

    async def _receipt(self, specs):
        """specs: list of (variant, qty, unit_cost). Creates a transfer + receipt layers."""
        Transfer = get_model("Transfer")
        CostLayer = get_model("CostLayer")
        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src,
            dest_location=self.dest,
        )
        for variant, qty, cost in specs:
            await CostLayer.create(
                product_variant=variant,
                location=self.dest,
                quantity=qty,
                remaining_qty=qty,
                unit_cost=cost,
                move_type="Receipt",
                transfer=transfer,
                company=self.company,
                currency=self.currency,
            )
        return transfer

    async def _value(self, variant):
        CostLayer = get_model("CostLayer")
        layers = await CostLayer.filter(product_variant=variant).all()
        return round(sum(l.total_cost or 0 for l in layers), 2)


class TestLandedCost(LandedCostTestBase):
    async def test_split_by_value(self):
        if not (self.variant_a and self.variant_b):
            self.skipTest("product variant fixtures not found")
        # A: 10 @ 30 = 300 ; B: 10 @ 10 = 100 ; total value 400
        transfer = await self._receipt([(self.variant_a, 10, 30.0), (self.variant_b, 10, 10.0)])

        LandedCost = get_model("LandedCost")
        LandedCostLine = get_model("LandedCostLine")
        lc = await LandedCost.create(
            transfer=transfer,
            company=self.company,
            currency=self.currency,
            split_method="By Value",
        )
        await LandedCostLine.create(landed_cost=lc, description="Freight", amount=100.0)

        await lc.action_validate()

        lc = await LandedCost.filter(id=lc.id).first()
        self.assertEqual(lc.state, "Done")
        # By value: A = 100 × 300/400 = 75 → 375 ; B = 25 → 125.
        self.assertAlmostEqual(await self._value(self.variant_a), 375.0, places=2)
        self.assertAlmostEqual(await self._value(self.variant_b), 125.0, places=2)

    async def test_split_by_quantity(self):
        if not (self.variant_a and self.variant_b):
            self.skipTest("product variant fixtures not found")
        # A: 30 @ 1 = 30 ; B: 10 @ 1 = 10 ; total qty 40
        transfer = await self._receipt([(self.variant_a, 30, 1.0), (self.variant_b, 10, 1.0)])

        LandedCost = get_model("LandedCost")
        LandedCostLine = get_model("LandedCostLine")
        lc = await LandedCost.create(
            transfer=transfer,
            company=self.company,
            currency=self.currency,
            split_method="By Quantity",
        )
        await LandedCostLine.create(landed_cost=lc, description="Duty", amount=80.0)

        await lc.action_validate()
        # By qty: A = 80 × 30/40 = 60 → 90 ; B = 20 → 30.
        self.assertAlmostEqual(await self._value(self.variant_a), 90.0, places=2)
        self.assertAlmostEqual(await self._value(self.variant_b), 30.0, places=2)

    async def test_validate_requires_cost_line(self):
        if not self.variant_a:
            self.skipTest("product variant fixture not found")
        transfer = await self._receipt([(self.variant_a, 5, 10.0)])
        LandedCost = get_model("LandedCost")
        lc = await LandedCost.create(transfer=transfer, company=self.company, currency=self.currency)
        with self.assertRaises(UserError):
            await lc.action_validate()
