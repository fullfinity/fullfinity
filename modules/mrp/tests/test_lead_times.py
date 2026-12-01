# SPDX-License-Identifier: Apache-2.0
"""Manufacturing lead time: planned duration, and backward scheduling from demand.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k lead_time
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from datetime import datetime, timedelta
from fullfinity.engine.utils import utc_now


class ManufacturingLeadTimeTestBase(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        Currency = get_model("Currency")

        self.currency = await Currency.filter(name="USD").first()
        if not self.currency:
            self.currency = await Currency.create(name="USD", symbol="$", rounding=0.01)

        self.company = await Company.create(name="Lead Time MRP Co", currency=self.currency)
        self.warehouse = await Warehouse.create(
            name="Lead Time WH", code="LT-WH", company=self.company
        )

        self.component = await Product.create(
            name="LT Component", track_inventory=True, company=self.company
        )
        self.component_variant = await ProductVariant.filter(
            product=self.component, active=True
        ).first()

        # No BOM operations at all — the unrouted case, which is what the product's
        # own lead time exists to describe.
        self.finished = await Product.create(
            name="LT Finished",
            track_inventory=True,
            company=self.company,
            manufacturing_lead_time=6,
        )
        self.finished_variant = await ProductVariant.filter(
            product=self.finished, active=True
        ).first()

        self.bom = await Bom.create(product=self.finished, quantity=1.0)
        await BomLine.create(
            bom=self.bom, component_variant=self.component_variant, quantity=1.0, sequence=10
        )


class TestUnroutedOrderGetsAPlannedDuration(ManufacturingLeadTimeTestBase):
    """A BOM with no operations still has to say how long the build takes."""

    async def test_scheduled_end_uses_the_products_lead_time(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        start = utc_now()

        mo = await ManufacturingOrder.create(
            product_variant=self.finished_variant,
            bom=self.bom,
            quantity=1.0,
            warehouse=self.warehouse,
            company=self.company,
            scheduled_start=start,
        )

        self.assertEqual((mo.scheduled_end - mo.scheduled_start).days, 6)

    async def test_no_lead_time_leaves_start_and_end_together(self):
        """Nothing invented for a product that never stated a duration."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        await self.finished.update(manufacturing_lead_time=0)
        start = utc_now()

        mo = await ManufacturingOrder.create(
            product_variant=self.finished_variant,
            bom=self.bom,
            quantity=1.0,
            warehouse=self.warehouse,
            company=self.company,
            scheduled_start=start,
        )

        self.assertEqual(mo.scheduled_end, mo.scheduled_start)


class TestAVariantInheritsTheProductsLeadTime(ManufacturingLeadTimeTestBase):
    """Blank on a variant means "the product's", not zero."""

    async def test_a_variant_nobody_seeded_inherits_the_products_lead_time(self):
        # Created on its own, as attribute generation creates variants: no copy of the
        # template's values, so a non-nullable number would store 0 and override the 6.
        variant = (
            await get_model("ProductVariant").create(product=self.finished.id, ctx={"skip_variant_merge": True})
        )[0]
        self.assertIsNone(variant.manufacturing_lead_time)

        await variant.compute_effective_manufacturing_lead_time()
        self.assertEqual(variant.effective_manufacturing_lead_time, 6)

    async def test_a_variant_can_deliberately_take_no_time(self):
        variant = (
            await get_model("ProductVariant").create(
                product=self.finished.id, manufacturing_lead_time=0, ctx={"skip_variant_merge": True}
            )
        )[0]

        await variant.compute_effective_manufacturing_lead_time()
        self.assertEqual(variant.effective_manufacturing_lead_time, 0)


class TestBackwardSchedulingFromDemand(ManufacturingLeadTimeTestBase):
    """An MO raised for future demand starts when it has to, not today."""

    async def _demand_transfer(self, scheduled_date):
        Transfer = get_model("Transfer")
        TransferType = get_model("TransferType")

        await self.warehouse.fetch_related("location_stock")
        transfer_type = await TransferType.filter(
            warehouse=self.warehouse, direction="Internal"
        ).first()
        if not transfer_type:
            transfer_type = await TransferType.create(
                name="LT Internal",
                code="LT-INT",
                direction="Internal",
                move_type="Internal",
                warehouse=self.warehouse,
                default_source_location=self.warehouse.location_stock,
                default_dest_location=self.warehouse.location_stock,
            )
        return await Transfer.create(
            transfer_type=transfer_type,
            warehouse=self.warehouse,
            company=self.company,
            source_location=self.warehouse.location_stock,
            dest_location=self.warehouse.location_stock,
            scheduled_date=scheduled_date,
        )

    async def test_start_is_the_demand_date_less_the_lead_time(self):
        demand_at = utc_now() + timedelta(days=20)
        transfer = await self._demand_transfer(demand_at)

        start = await transfer._manufacture_start_date(self.finished_variant)

        self.assertEqual((demand_at - start).days, 6)

    async def test_late_demand_starts_now_rather_than_in_the_past(self):
        """Backdating a start would hide the fact that the demand is already late."""
        transfer = await self._demand_transfer(utc_now() + timedelta(days=1))

        start = await transfer._manufacture_start_date(self.finished_variant)

        self.assertGreaterEqual(start, utc_now() - timedelta(seconds=30))

    async def test_start_buffer_pulls_production_earlier(self):
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("manufacturing_start_buffer_days", 4, self.company.id)

        demand_at = utc_now() + timedelta(days=20)
        transfer = await self._demand_transfer(demand_at)

        start = await transfer._manufacture_start_date(self.finished_variant)

        self.assertEqual((demand_at - start).days, 10)
