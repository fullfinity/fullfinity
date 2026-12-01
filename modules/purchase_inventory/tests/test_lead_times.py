# SPDX-License-Identifier: Apache-2.0
"""Procurement dates the purchase orders it raises.

Procurement runs headlessly, so none of the form effects apply — these cover the
handler that dates a PO created from demand, including the fallback used when the
vendor has no lead time on file.

Run with:
    ./fullfinity-server -c config.yaml test --module purchase_inventory -k lead_time
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from datetime import date, datetime, timedelta
from fullfinity.engine.utils import utc_now


class ProcurementLeadTimeTestBase(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")
        Contact = get_model("Contact")
        ProductVendor = get_model("ProductVendor")

        self.company = await Company.create(name="Lead Time Buy Co")
        self.stock_loc = await Location.create(name="LTB Stock", location_type="Storage")
        self.customer_loc = await Location.create(name="LTB Customer", location_type="Customer")

        self.warehouse = await Warehouse.create(
            name="LTB Warehouse", code="LTB-WH", company=self.company
        )
        self.outbound_tt = await TransferType.create(
            name="LTB Deliveries",
            code="LTB-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_loc,
            default_dest_location=self.customer_loc,
            reservation_policy="None",
        )

        self.vendor = await Contact.create(name="LTB Vendor", is_vendor=True)

        self.buy_route = await Route.create(
            name="LTB Buy Route", code="LTB-BUY", route_type="Supply", applies_to_product=True
        )
        self.product = await Product.create(
            name="LTB Product",
            track_inventory=True,
            procurement_trigger="To Stock",
            cost_price=50.0,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        await self.product.update(routes=[["set", [self.buy_route.id]]])

        self.buy_step = await RouteStep.create(
            route=self.buy_route, sequence=10, name="Buy Step", action="Buy", auto_confirm=False
        )
        await self.product.update(procurement_trigger="On Demand")

        self.vendor_entry = await ProductVendor.create(
            vendor=self.vendor, product=self.product, price=75.0, min_qty=1, lead_time=12
        )

    async def _demand(self, qty=5, scheduled_date=None):
        """A confirmed delivery for stock we don't have — the demand procurement serves."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.outbound_tt,
            warehouse=self.warehouse,
            company=self.company,
            source_location=self.stock_loc,
            dest_location=self.customer_loc,
            scheduled_date=scheduled_date or utc_now(),
            origin="LTB-DEMAND",
        )
        await TransferPlan.create(
            transfer=transfer, product_variant=self.variant, quantity=qty
        )
        await transfer.action_confirm()
        return transfer

    async def _the_po(self):
        po = await get_model("PurchaseOrder").filter(vendor=self.vendor.id).first()
        self.assertIsNotNone(po, "procurement should have raised a purchase order")
        return po


class TestProcuredOrderIsDated(ProcurementLeadTimeTestBase):
    async def test_expected_date_comes_from_the_vendor_lead_time(self):
        await self._demand()

        po = await self._the_po()
        self.assertEqual(po.expected_date, date.today() + timedelta(days=12))

    async def test_receipt_buffer_is_added_on_top(self):
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("purchase_receipt_buffer_days", 3, self.company.id)

        await self._demand()

        po = await self._the_po()
        self.assertEqual(po.expected_date, date.today() + timedelta(days=15))

    async def test_merged_demand_pushes_the_date_out_never_in(self):
        """Two rounds of demand share one draft PO, which arrives once."""
        ProductVendor = get_model("ProductVendor")
        await self._demand()
        po = await self._the_po()
        self.assertEqual(po.expected_date, date.today() + timedelta(days=12))

        # A slower quote now applies; the next demand merges into the same draft.
        await self.vendor_entry.update(lead_time=30)
        await self._demand()

        po = await self._the_po()
        self.assertEqual(po.expected_date, date.today() + timedelta(days=30))

        # And a faster one afterwards must not pull the whole receipt forward.
        await self.vendor_entry.update(lead_time=1)
        await self._demand()

        po = await self._the_po()
        self.assertEqual(po.expected_date, date.today() + timedelta(days=30))

    async def test_vendor_without_a_lead_time_falls_back_to_the_demand_date(self):
        """The demand date is the only statement of when this is due — use it."""
        await self.vendor_entry.update(lead_time=0)

        await self._demand(scheduled_date=utc_now() + timedelta(days=9))

        po = await self._the_po()
        self.assertEqual(po.expected_date, date.today() + timedelta(days=9))


class TestReplenishmentRuleLeadTimeReachesThePo(ProcurementLeadTimeTestBase):
    """The free reorder path honours the rule's own lead time, as the planner does."""

    async def test_rule_lead_days_dates_the_purchase_order(self):
        ReplenishmentRule = get_model("ReplenishmentRule")
        await self.vendor_entry.update(lead_time=0)

        rule = await ReplenishmentRule.create(
            product_variant=self.variant,
            location=self.stock_loc,
            warehouse=self.warehouse,
            minimum_qty=10,
            maximum_qty=50,
            replenish_method="Buy",
            lead_days=8,
        )
        await rule.action_run_replenishment()

        po = await self._the_po()
        self.assertEqual(po.expected_date, date.today() + timedelta(days=8))

    async def test_a_specific_vendor_lead_time_beats_the_rules_estimate(self):
        ReplenishmentRule = get_model("ReplenishmentRule")

        rule = await ReplenishmentRule.create(
            product_variant=self.variant,
            location=self.stock_loc,
            warehouse=self.warehouse,
            minimum_qty=10,
            maximum_qty=50,
            replenish_method="Buy",
            lead_days=2,
        )
        await rule.action_run_replenishment()

        po = await self._the_po()
        self.assertEqual(po.expected_date, date.today() + timedelta(days=12))
