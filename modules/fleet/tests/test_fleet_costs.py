# SPDX-License-Identifier: Apache-2.0
"""Cost of ownership — fuel spend, distance, and amortized contract cost.

`total_cost_of_ownership` is what a fleet manager compares vehicles on, so the
two inputs have to mean what they claim:

  * **Distance is the odometer *span* across fuel entries**, not a sum of
    anything. One fill-up gives no span at all (you cannot measure distance from
    a single reading), and the cost-per-distance figure must not divide by it.

  * **Contract cost is what has been *incurred to date***, not the headline
    amount. A £1,200/year lease signed last month has cost about £100 so far, and
    reporting the full £1,200 would make a new vehicle look ruinous. A contract
    that has ended stops accruing at its end date, not today.

Every field here is a non-stored compute, so it is read back through hydration.

Run with:
    ./fullfinity-server -c config.yaml test --module fleet -k test_fleet_costs
"""

from datetime import date, timedelta

from fullfinity.engine.testing import TestCase

from fullfinity.modules.fleet.tests.test_fleet_operations import FleetTestBase

COST_FIELDS = {
    "total_fuel_cost", "distance_covered", "cost_per_km",
    "total_contract_cost", "total_cost_of_ownership",
}


class CostTestBase(FleetTestBase):
    async def _costs(self, vehicle):
        return await self._reload(vehicle, fields=COST_FIELDS)

    async def _contract(self, vehicle, amount, recurrence, start=None, end=None):
        return (await self.VehicleContract.create(
            name=f"{recurrence} contract", vehicle=vehicle.id, contract_type="Lease",
            amount=amount, recurrence=recurrence,
            start_date=start, end_date=end, currency=self.currency.id,
        ))[0]


class TestFuelCosts(CostTestBase):
    async def test_fuel_cost_sums_every_entry(self):
        vehicle = await self._vehicle()
        await self._fuel(vehicle, quantity=40.0, price=1.50, odometer=10000)
        await self._fuel(vehicle, quantity=50.0, price=1.60, odometer=10500)

        costs = await self._costs(vehicle)
        self.assertEqual(costs.total_fuel_cost, 60.0 + 80.0)

    async def test_distance_is_the_odometer_span(self):
        vehicle = await self._vehicle()
        await self._fuel(vehicle, odometer=10000)
        await self._fuel(vehicle, odometer=10800)
        await self._fuel(vehicle, odometer=11500)

        self.assertEqual((await self._costs(vehicle)).distance_covered, 1500.0)

    async def test_a_single_fill_up_gives_no_distance(self):
        """You cannot measure a span from one reading — and the cost-per-distance
        figure must not divide by it."""
        vehicle = await self._vehicle()
        await self._fuel(vehicle, quantity=40.0, price=1.50, odometer=10000)

        costs = await self._costs(vehicle)
        self.assertEqual(costs.distance_covered, 0.0)
        self.assertEqual(costs.cost_per_km, 0.0)

    async def test_cost_per_distance_divides_spend_by_span(self):
        vehicle = await self._vehicle()
        await self._fuel(vehicle, quantity=50.0, price=2.00, odometer=10000)
        await self._fuel(vehicle, quantity=50.0, price=2.00, odometer=11000)

        costs = await self._costs(vehicle)
        self.assertEqual(costs.total_fuel_cost, 200.0)
        self.assertEqual(costs.distance_covered, 1000.0)
        self.assertEqual(costs.cost_per_km, 0.2)

    async def test_entries_without_an_odometer_do_not_break_the_span(self):
        vehicle = await self._vehicle()
        await self._fuel(vehicle, quantity=10.0, price=1.0, odometer=10000)
        await self._fuel(vehicle, quantity=10.0, price=1.0, odometer=0.0)
        await self._fuel(vehicle, quantity=10.0, price=1.0, odometer=10600)

        costs = await self._costs(vehicle)
        self.assertEqual(costs.distance_covered, 600.0)
        self.assertEqual(costs.total_fuel_cost, 30.0, "the entry still counts as spend")

    async def test_a_vehicle_with_no_fuel_entries_reports_zeroes(self):
        vehicle = await self._vehicle()
        costs = await self._costs(vehicle)
        self.assertEqual(costs.total_fuel_cost, 0.0)
        self.assertEqual(costs.distance_covered, 0.0)
        self.assertEqual(costs.cost_per_km, 0.0)
        self.assertEqual(costs.total_cost_of_ownership, 0.0)

    async def test_another_vehicles_fuel_is_not_counted(self):
        vehicle = await self._vehicle(name="Counted Van")
        other = await self._vehicle(name="Other Van")
        await self._fuel(vehicle, quantity=10.0, price=1.0)
        await self._fuel(other, quantity=999.0, price=9.0)

        self.assertEqual((await self._costs(vehicle)).total_fuel_cost, 10.0)


class TestContractAmortization(CostTestBase):
    async def test_a_one_time_cost_counts_in_full(self):
        vehicle = await self._vehicle()
        await self._contract(
            vehicle, 5000.0, "One-time", start=date.today() - timedelta(days=10),
        )
        self.assertEqual((await self._costs(vehicle)).total_contract_cost, 5000.0)

    async def test_a_yearly_contract_accrues_pro_rata(self):
        """A £1,200/year lease one year in has cost about £1,200 — not more, and
        crucially not the full amount from day one."""
        vehicle = await self._vehicle()
        await self._contract(
            vehicle, 1200.0, "Yearly", start=date.today() - timedelta(days=365),
        )
        cost = (await self._costs(vehicle)).total_contract_cost
        self.assertLess(abs(cost - 1200.0), 5.0, f"expected ~1200 incurred, got {cost}")

    async def test_a_brand_new_yearly_contract_has_barely_accrued(self):
        vehicle = await self._vehicle()
        await self._contract(
            vehicle, 1200.0, "Yearly", start=date.today() - timedelta(days=30),
        )
        cost = (await self._costs(vehicle)).total_contract_cost
        self.assertLess(abs(cost - 1200.0 * (30 / 365.25)), 1.0, f"unexpected accrual {cost}")
        self.assertLess(cost, 200.0, "a month-old annual lease has not cost a year")

    async def test_a_monthly_contract_accrues_per_month(self):
        vehicle = await self._vehicle()
        await self._contract(
            vehicle, 300.0, "Monthly", start=date.today() - timedelta(days=91),
        )
        cost = (await self._costs(vehicle)).total_contract_cost
        self.assertLess(abs(cost - 300.0 * (91 / 30.44)), 5.0, f"unexpected accrual {cost}")

    async def test_a_contract_starting_today_has_accrued_nothing(self):
        vehicle = await self._vehicle()
        await self._contract(vehicle, 1200.0, "Yearly", start=date.today())
        self.assertEqual((await self._costs(vehicle)).total_contract_cost, 0.0)

    async def test_a_future_contract_has_accrued_nothing(self):
        vehicle = await self._vehicle()
        await self._contract(
            vehicle, 1200.0, "Yearly", start=date.today() + timedelta(days=30),
        )
        self.assertEqual((await self._costs(vehicle)).total_contract_cost, 0.0)

    async def test_an_ended_contract_stops_accruing_at_its_end_date(self):
        """A lease that ended a year ago must not keep billing the vehicle for
        every day since."""
        vehicle = await self._vehicle()
        await self._contract(
            vehicle, 1200.0, "Yearly",
            start=date.today() - timedelta(days=730),
            end=date.today() - timedelta(days=365),
        )
        cost = (await self._costs(vehicle)).total_contract_cost
        self.assertLess(abs(cost - 1200.0), 5.0, f"one year of accrual then stop, got {cost}")

    async def test_a_zero_amount_contract_costs_nothing(self):
        vehicle = await self._vehicle()
        await self._contract(
            vehicle, 0.0, "Yearly", start=date.today() - timedelta(days=365),
        )
        self.assertEqual((await self._costs(vehicle)).total_contract_cost, 0.0)

    async def test_a_recurring_contract_with_no_start_counts_in_full(self):
        """Nothing to prorate from — better to report the known amount than zero."""
        vehicle = await self._vehicle()
        await self._contract(vehicle, 800.0, "Yearly", start=None)
        self.assertEqual((await self._costs(vehicle)).total_contract_cost, 800.0)

    async def test_multiple_contracts_accumulate(self):
        vehicle = await self._vehicle()
        await self._contract(vehicle, 5000.0, "One-time", start=date.today() - timedelta(days=10))
        await self._contract(vehicle, 600.0, "One-time", start=date.today() - timedelta(days=10))
        self.assertEqual((await self._costs(vehicle)).total_contract_cost, 5600.0)


class TestTotalCostOfOwnership(CostTestBase):
    async def test_it_is_fuel_plus_incurred_contract_cost(self):
        vehicle = await self._vehicle()
        await self._fuel(vehicle, quantity=100.0, price=2.0, odometer=10000)
        await self._fuel(vehicle, quantity=100.0, price=2.0, odometer=11000)
        await self._contract(vehicle, 3000.0, "One-time", start=date.today() - timedelta(days=5))

        costs = await self._costs(vehicle)
        self.assertEqual(costs.total_fuel_cost, 400.0)
        self.assertEqual(costs.total_contract_cost, 3000.0)
        self.assertEqual(costs.total_cost_of_ownership, 3400.0)

    async def test_fuel_alone_is_the_whole_cost_when_there_are_no_contracts(self):
        vehicle = await self._vehicle()
        await self._fuel(vehicle, quantity=20.0, price=1.5)
        costs = await self._costs(vehicle)
        self.assertEqual(costs.total_cost_of_ownership, 30.0)


class TestCounts(CostTestBase):
    async def test_fuel_and_contract_counts(self):
        vehicle = await self._vehicle()
        await self._fuel(vehicle)
        await self._fuel(vehicle)
        await self._contract(vehicle, 100.0, "One-time", start=date.today())

        fresh = await self._reload(vehicle, fields={"fuel_log_count", "contract_count"})
        self.assertEqual(fresh.fuel_log_count, 2)
        self.assertEqual(fresh.contract_count, 1)


class TestNextRenewal(CostTestBase):
    async def test_it_reports_the_soonest_active_contract_expiry(self):
        vehicle = await self._vehicle()
        soon = date.today() + timedelta(days=30)
        later = date.today() + timedelta(days=200)
        await self._contract(vehicle, 100.0, "Yearly", start=date.today(), end=later)
        await self._contract(vehicle, 100.0, "Yearly", start=date.today(), end=soon)

        fresh = await self._reload(vehicle, fields={"next_renewal_date"})
        self.assertEqual(fresh.next_renewal_date, soon)

    async def test_an_expired_contract_is_not_a_renewal(self):
        vehicle = await self._vehicle()
        await self._contract(
            vehicle, 100.0, "Yearly",
            start=date.today() - timedelta(days=400), end=date.today() - timedelta(days=30),
        )
        fresh = await self._reload(vehicle, fields={"next_renewal_date"})
        self.assertIsNone(fresh.next_renewal_date)

    async def test_a_warranty_expiry_counts_as_a_renewal_date(self):
        warranty = date.today() + timedelta(days=45)
        vehicle = await self._vehicle(warranty_expiration=warranty)
        fresh = await self._reload(vehicle, fields={"next_renewal_date"})
        self.assertEqual(fresh.next_renewal_date, warranty)

    async def test_the_soonest_of_contract_or_warranty_wins(self):
        warranty = date.today() + timedelta(days=90)
        vehicle = await self._vehicle(warranty_expiration=warranty)
        contract_end = date.today() + timedelta(days=20)
        await self._contract(vehicle, 100.0, "Yearly", start=date.today(), end=contract_end)

        fresh = await self._reload(vehicle, fields={"next_renewal_date"})
        self.assertEqual(fresh.next_renewal_date, contract_end)

    async def test_no_contracts_and_no_warranty_means_no_renewal(self):
        vehicle = await self._vehicle()
        fresh = await self._reload(vehicle, fields={"next_renewal_date"})
        self.assertIsNone(fresh.next_renewal_date)


class TestOverviewPeriod(CostTestBase):
    """The Overview's Fuel and Avg Cost / Distance are for the chosen period, each with the
    period before; the distance driven in a period runs from the last reading before it."""

    async def test_fuel_and_cost_per_distance_follow_the_period(self):
        from fullfinity.engine.base import company_today, get_model
        from fullfinity.engine.periods import period as reporting_period
        from fullfinity.engine.q_expression_utils import eval_q

        model = (await self.VehicleModel.create(name="Period Van", brand="Test"))[0]
        vehicle = await self._vehicle(name="Period Van 01", vehicle_model=model.id)
        await self.company.fetch_related("currency")
        currency = self.company.currency
        today = await company_today()

        async def fuel(cost, odometer, when):
            return (await self.FuelLog.create(
                vehicle=vehicle.id, quantity=cost, price_per_unit=1.0, odometer=odometer,
                date=when, currency=currency.id,
            ))[0]

        earlier = await fuel(10.0, 1000.0, today - timedelta(days=45))
        await fuel(30.0, 1300.0, today - timedelta(days=10))
        await fuel(20.0, 1500.0, today)

        Overview = get_model("FleetOverview")
        m = await Overview._compute(self.env, model_id=model.id, company_ids=None, period="Last 30 Days")
        self.assertAlmostEqual(m["fuel_cost"], 50.0, places=2)
        # 1000 (the last reading before the period) to 1500: 500 driven on 50 spent.
        self.assertAlmostEqual(m["avg_cost_per_km"], 0.1, places=4)
        self.assertAlmostEqual(m["fuel_cost_before"], 10.0, places=2)
        # One reading and nothing before it measures no distance.
        self.assertEqual(m["avg_cost_per_km_before"], 0.0)

        overview = await Overview.new({"vehicle_model": model.id, "period": "Last 30 Days"})
        action = await overview.action_view_fuel()
        opened = {log.id for log in await self.FuelLog.filter(eval_q(action["global_filter"])).all()}
        self.assertEqual(len(opened), 2)
        self.assertNotIn(earlier.id, opened)
        self.assertEqual((await reporting_period("Last 30 Days")).end, today + timedelta(days=1))
