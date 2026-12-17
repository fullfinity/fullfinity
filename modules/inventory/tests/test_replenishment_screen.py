# SPDX-License-Identifier: Apache-2.0
"""The Replenishment screen: what needs ordering, by when, and why."""
from datetime import date, datetime, timedelta, timezone

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.inventory.models._replenishment import Event, project


TODAY = date(2026, 3, 2)


class TestProjection(TestCase):
    """The one projection the screen and the scheduled job share."""

    async def test_demand_after_the_lead_time_is_not_ordered_for_yet(self):
        events = [
            Event(day=TODAY + timedelta(days=3), quantity=-10, document="OUT/1"),
            Event(day=TODAY + timedelta(days=90), quantity=-40, document="OUT/2"),
        ]
        p = project(0, events, today=TODAY, lead_days=7)
        self.assertEqual(p.outgoing, 10, "a delivery in three months must not order stock today")
        self.assertEqual(p.suggested, 10)
        self.assertEqual(p.short_on, TODAY + timedelta(days=3))
        self.assertEqual(p.order_by, TODAY - timedelta(days=4))
        self.assertEqual(p.first_short.document, "OUT/1")
        self.assertEqual(p.demand_documents, 1)

    async def test_supply_counts_whenever_it_is_due(self):
        """Ordering again because a receipt lands late would buy the same goods twice."""
        events = [
            Event(day=TODAY + timedelta(days=1), quantity=-10, document="OUT/1"),
            Event(day=TODAY + timedelta(days=30), quantity=10, document="IN/1"),
        ]
        p = project(0, events, today=TODAY, lead_days=0)
        self.assertFalse(p.needs_order)
        self.assertEqual(p.suggested, 0)

    async def test_a_rule_tops_up_to_its_maximum_in_multiples(self):
        p = project(3, [], today=TODAY, threshold=5, target=20, multiple=6)
        self.assertTrue(p.needs_order)
        self.assertEqual(p.short_on, TODAY, "already below the minimum: short today")
        self.assertEqual(p.suggested, 18, "17 to reach the maximum, rounded up to multiples of 6")

    async def test_at_the_minimum_is_not_short(self):
        p = project(5, [], today=TODAY, threshold=5, target=20)
        self.assertFalse(p.needs_order)

    async def test_overdue_and_undated_documents_count_as_today(self):
        events = [
            Event(day=TODAY - timedelta(days=10), quantity=-4, document="OUT/late"),
            Event(day=None, quantity=-1, document="OUT/undated"),
        ]
        p = project(0, events, today=TODAY)
        self.assertEqual(p.outgoing, 5)
        self.assertEqual(p.short_on, TODAY)
        self.assertTrue(all(step.day == TODAY for step in p.steps))

    async def test_the_timeline_marks_where_stock_first_falls_short(self):
        events = [
            Event(day=TODAY + timedelta(days=1), quantity=-2, document="OUT/1"),
            Event(day=TODAY + timedelta(days=2), quantity=-5, document="OUT/2"),
            Event(day=TODAY + timedelta(days=3), quantity=-5, document="OUT/3"),
        ]
        p = project(4, events, today=TODAY, lead_days=5)
        self.assertEqual([s.projected for s in p.steps], [2, -3, -8])
        self.assertEqual([s.crosses for s in p.steps], [False, True, False])
        self.assertEqual(p.first_short.document, "OUT/2")


class TestReplenishmentScreen(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")

        self.stock = await Location.create(name="Stock", location_type="Storage")
        self.reserve = await Location.create(name="Reserve", location_type="Storage")
        self.customers = await Location.create(name="Customers", location_type="Customer")
        self.warehouse = await Warehouse.create(
            name="Screen Warehouse",
            code="SCRN",
            location_input=await Location.create(name="Input", location_type="Storage"),
            location_output=await Location.create(name="Output", location_type="Storage"),
            location_stock=self.stock,
        )
        await self.stock.update(warehouse=self.warehouse)
        await self.reserve.update(warehouse=self.warehouse)

        self.product = await Product.create(name="Screen Widget", track_inventory=True, tracking="None")
        self.variant = await get_model("ProductVariant").filter(product=self.product).first()

    async def _delivery(self, quantity, days_ahead=0):
        Transfer = get_model("Transfer")
        transfer = await Transfer.create(
            transfer_type=await get_model("TransferType").get_internal_transfer_type(warehouse=self.warehouse),
            warehouse=self.warehouse,
            source_location=self.stock,
            dest_location=self.customers,
            scheduled_date=datetime.now(timezone.utc) + timedelta(days=days_ahead),
        )
        await get_model("TransferPlan").create(
            transfer=transfer, product_variant=self.variant, quantity=quantity
        )
        return transfer

    async def _need(self):
        return await get_model("ReplenishmentNeed").filter(
            product_variant=self.variant.id, location=self.stock.id
        ).first()

    async def test_a_product_with_no_rule_is_listed_when_demand_takes_it_below_zero(self):
        """The case the screen exists for: a "To Stock" product, no rule, no stock, and an
        order to deliver. Nothing raises supply for it, so it must appear here."""
        delivery = await self._delivery(10)
        await self.run_jobs()

        need = await self._need()
        self.assertIsNotNone(need, "a short To Stock product with no rule was not listed")
        self.assertIsNone(need.rule_id)
        self.assertEqual(need.outgoing_qty, 10)
        self.assertEqual(need.projected_qty, -10)
        self.assertEqual(need.suggested_qty, 10)
        delivery = await get_model("Transfer").filter(id=delivery.id).first()
        self.assertEqual(need.first_short_document, delivery.name)
        self.assertEqual(need.demand_documents, 1)

        await need.fetch_related("lines")
        self.assertEqual(len(need.lines), 1)
        self.assertEqual(need.lines[0].transfer_id, delivery.id)
        self.assertTrue(need.lines[0].first_short)

    async def test_an_order_driven_product_with_no_rule_is_not_listed(self):
        """An On Demand or To Order product raises its own supply as demand arrives."""
        choices = get_model("Product").get_fields()["procurement_trigger"].choices
        if "On Demand" not in choices:
            self.skipTest("no module that procures on demand is installed")
        await self.product.update(procurement_trigger="On Demand")
        await self._delivery(10)
        await get_model("ReplenishmentNeed").refresh(product_variant_ids=[self.variant.id])
        self.assertIsNone(await self._need())

    async def test_ordering_raises_the_order_and_clears_the_row(self):
        StockLevel = get_model("StockLevel")
        await StockLevel.create(product_variant=self.variant, location=self.reserve, quantity=100)
        await self._delivery(10)
        ReplenishmentNeed = get_model("ReplenishmentNeed")
        await ReplenishmentNeed.refresh(product_variant_ids=[self.variant.id])
        need = await self._need()
        await need.update(replenish_method="Transfer", source_location=self.reserve.id)

        result = await ReplenishmentNeed.action_order([need])

        self.assertEqual(result["color"], "green", result["message"])
        moved = await get_model("TransferPlan").filter(
            product_variant=self.variant.id,
            transfer__source_location=self.reserve.id,
            transfer__dest_location=self.stock.id,
        ).all()
        self.assertEqual(sum(plan.quantity for plan in moved), 10)
        self.assertIsNone(await self._need(), "the row stayed after its shortfall was ordered")

    async def test_a_method_no_installed_app_carries_out_is_refused_in_words(self):
        """A row can name Buy without Purchasing installed (a rule saved earlier, a Method
        picked by hand). Ordering it used to look up the purchase-order model and crash;
        it is reported as a row that could not be ordered, with the reason."""
        Rule = get_model("ReplenishmentRule")
        missing = [m for m in ("Buy", "Manufacture") if m not in Rule.available_replenish_methods()]
        if not missing:
            self.skipTest("every replenishment method's app is installed")
        await self._delivery(10)
        ReplenishmentNeed = get_model("ReplenishmentNeed")
        await ReplenishmentNeed.refresh(product_variant_ids=[self.variant.id])
        need = await self._need()
        await need.update(replenish_method=missing[0])

        result = await ReplenishmentNeed.action_order([need])

        self.assertEqual(result["color"], "red", result["message"])
        self.assertIn("isn't installed", result["message"])

    async def test_the_person_s_quantity_and_method_survive_a_refresh(self):
        await self._delivery(10)
        ReplenishmentNeed = get_model("ReplenishmentNeed")
        await ReplenishmentNeed.refresh(product_variant_ids=[self.variant.id])
        need = await self._need()
        await need.update(order_qty=25, replenish_method="Transfer")

        await self._delivery(5)
        await ReplenishmentNeed.refresh(product_variant_ids=[self.variant.id])

        need = await self._need()
        self.assertEqual(need.suggested_qty, 15, "the new demand was not picked up")
        self.assertEqual(need.order_qty, 25)
        self.assertEqual(need.replenish_method, "Transfer")

    async def test_a_rule_left_for_review_is_listed_but_not_ordered(self):
        Rule = get_model("ReplenishmentRule")
        Transfer = get_model("Transfer")
        StockLevel = get_model("StockLevel")
        await StockLevel.create(product_variant=self.variant, location=self.reserve, quantity=100)
        rule = await Rule.create(
            product_variant=self.variant,
            location=self.stock,
            minimum_qty=5,
            maximum_qty=20,
            replenish_method="Transfer",
            source_location=self.reserve,
            order_automatically=False,
        )
        before = await Transfer.filter(source_location=self.reserve.id).count()

        await Rule.run_scheduled_replenishment()

        self.assertEqual(await Transfer.filter(source_location=self.reserve.id).count(), before,
                         "the daily run ordered for a rule set not to order automatically")
        need = await get_model("ReplenishmentNeed").filter(rule=rule.id).first()
        self.assertIsNotNone(need, "the rule waiting for review is not on the screen")
        self.assertEqual(need.suggested_qty, 20)

    async def test_demand_beyond_the_lead_time_waits(self):
        await self._delivery(10, days_ahead=60)
        await get_model("ReplenishmentNeed").refresh(product_variant_ids=[self.variant.id])
        self.assertIsNone(await self._need(), "a delivery two months out was ordered for today")
