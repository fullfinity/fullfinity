# SPDX-License-Identifier: Apache-2.0
"""Fleet operations — fuel, custody, contracts, and the cost analytics over them.

A vehicle *is* an Equipment record; Fleet adds the operating layer. Two seams are
worth pinning hard:

  * **The odometer is the Equipment meter.** A fuel entry that captures an
    odometer reading must append an Equipment meter reading, or the vehicle's
    meter-based preventive maintenance plans never trigger — a service interval
    that silently stops firing is the expensive failure here.

  * **Custody is a history, not a field.** `Equipment.driver` is derived from the
    latest *open* assignment. Writing it directly would lose who had the vehicle
    before, so the derivation has to survive create, edit, close-out and delete.

Cost analytics (fuel spend, cost per distance, amortized contract cost) are all
non-stored computes, so they are read back through hydration.

Run with:
    ./fullfinity-server -c config.yaml test --module fleet -k test_fleet_operations
"""

from datetime import date, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class FleetTestBase(TestCase):
    async def setUp(self):
        self.Equipment = get_model("Equipment")
        self.FuelLog = get_model("FuelLog")
        self.VehicleAssignment = get_model("VehicleAssignment")
        self.VehicleContract = get_model("VehicleContract")
        self.VehicleModel = get_model("VehicleModel")
        self.Contact = get_model("Contact")
        self.Company = get_model("Company")
        self.Currency = get_model("Currency")

        self.company = await self.Company.filter().first()
        self.currency = await self.Currency.filter(name="USD").first() or await self.Currency.filter().first()
        self.driver = (await self.Contact.create(name="Alex Driver"))[0]
        self.other_driver = (await self.Contact.create(name="Sam Driver"))[0]

    async def _vehicle(self, name="Fleet Van 01", **vals):
        vals.setdefault("is_vehicle", True)
        vals.setdefault("company", self.company.id)
        return (await self.Equipment.create(name=name, **vals))[0]

    async def _reload(self, vehicle, fields=None):
        fresh = await self.Equipment.filter(id=vehicle.id).first()
        if fields:
            await fresh.hydrate_calculated_fields(only_fields=set(fields))
        return fresh

    async def _fuel(self, vehicle, quantity=50.0, price=1.5, odometer=0.0, when=None):
        return (await self.FuelLog.create(
            vehicle=vehicle.id, quantity=quantity, price_per_unit=price,
            odometer=odometer, date=when or date.today(), currency=self.currency.id,
        ))[0]


class TestFuelLog(FleetTestBase):
    async def test_the_total_is_quantity_times_unit_price(self):
        vehicle = await self._vehicle()
        log = await self._fuel(vehicle, quantity=42.0, price=1.75)
        log = await self.FuelLog.filter(id=log.id).first()
        self.assertEqual(log.total, 73.5)

    async def test_the_total_follows_an_edit(self):
        vehicle = await self._vehicle()
        log = await self._fuel(vehicle, quantity=40.0, price=2.0)
        await log.update(quantity=50.0)
        self.assertEqual((await self.FuelLog.filter(id=log.id).first()).total, 100.0)

    async def test_a_zero_priced_entry_totals_zero(self):
        """A company-card fill-up with no price recorded must not poison the
        analytics with a None."""
        vehicle = await self._vehicle()
        log = await self._fuel(vehicle, quantity=30.0, price=0.0)
        self.assertEqual((await self.FuelLog.filter(id=log.id).first()).total, 0.0)


class TestOdometerFeedsTheMeter(FleetTestBase):
    """The link that keeps preventive maintenance alive."""

    async def _readings(self, vehicle):
        Reading = get_model("EquipmentMeterReading")
        return await Reading.filter(equipment=vehicle.id).order_by("value ASC").all()

    async def test_a_fuel_entry_with_an_odometer_records_a_meter_reading(self):
        vehicle = await self._vehicle()
        await self._fuel(vehicle, odometer=12500.0)

        readings = await self._readings(vehicle)
        self.assertEqual(len(readings), 1)
        self.assertEqual(readings[0].value, 12500.0)

    async def test_an_entry_without_an_odometer_records_nothing(self):
        vehicle = await self._vehicle()
        await self._fuel(vehicle, odometer=0.0)
        self.assertEqual(await self._readings(vehicle), [])

    async def test_repeated_fills_build_the_meter_history(self):
        vehicle = await self._vehicle()
        await self._fuel(vehicle, odometer=10000.0, when=date.today() - timedelta(days=20))
        await self._fuel(vehicle, odometer=11000.0, when=date.today() - timedelta(days=10))
        await self._fuel(vehicle, odometer=12000.0)

        self.assertEqual([r.value for r in await self._readings(vehicle)],
                         [10000.0, 11000.0, 12000.0])

    async def test_the_same_reading_is_not_duplicated(self):
        """Editing an entry must not stack a second identical meter reading."""
        vehicle = await self._vehicle()
        log = await self._fuel(vehicle, odometer=15000.0)
        await log.update(quantity=60.0, odometer=15000.0)

        self.assertEqual(len(await self._readings(vehicle)), 1)

    async def test_correcting_the_odometer_records_the_new_reading(self):
        vehicle = await self._vehicle()
        log = await self._fuel(vehicle, odometer=15000.0)
        await log.update(odometer=15500.0)

        values = [r.value for r in await self._readings(vehicle)]
        self.assertIn(15500.0, values)


class TestDriverCustody(FleetTestBase):
    async def test_an_open_assignment_sets_the_current_driver(self):
        vehicle = await self._vehicle()
        await self.VehicleAssignment.create(vehicle=vehicle.id, driver=self.driver.id)
        self.assertEqual((await self._reload(vehicle)).driver_id, self.driver.id)

    async def test_a_newer_open_assignment_takes_over(self):
        vehicle = await self._vehicle()
        await self.VehicleAssignment.create(
            vehicle=vehicle.id, driver=self.driver.id,
            start_date=date.today() - timedelta(days=30),
        )
        await self.VehicleAssignment.create(
            vehicle=vehicle.id, driver=self.other_driver.id, start_date=date.today(),
        )
        self.assertEqual((await self._reload(vehicle)).driver_id, self.other_driver.id)

    async def test_closing_the_only_assignment_clears_the_driver(self):
        """The vehicle is back in the pool — leaving the last driver on it would
        misreport who is responsible for it."""
        vehicle = await self._vehicle()
        assignment = (await self.VehicleAssignment.create(
            vehicle=vehicle.id, driver=self.driver.id,
        ))[0]
        await assignment.update(end_date=date.today())

        self.assertIsNone((await self._reload(vehicle)).driver_id)

    async def test_closing_one_assignment_falls_back_to_the_other_open_one(self):
        vehicle = await self._vehicle()
        older = (await self.VehicleAssignment.create(
            vehicle=vehicle.id, driver=self.driver.id,
            start_date=date.today() - timedelta(days=30),
        ))[0]
        newer = (await self.VehicleAssignment.create(
            vehicle=vehicle.id, driver=self.other_driver.id, start_date=date.today(),
        ))[0]

        await newer.update(end_date=date.today())
        self.assertEqual((await self._reload(vehicle)).driver_id, self.driver.id)

    async def test_deleting_an_assignment_resyncs_the_driver(self):
        vehicle = await self._vehicle()
        assignment = (await self.VehicleAssignment.create(
            vehicle=vehicle.id, driver=self.driver.id,
        ))[0]
        await assignment.delete()

        self.assertIsNone((await self._reload(vehicle)).driver_id)

    async def test_the_custody_history_survives_a_handover(self):
        """The point of modelling custody as records: who had it before is still
        answerable after the vehicle changes hands."""
        vehicle = await self._vehicle()
        first = (await self.VehicleAssignment.create(
            vehicle=vehicle.id, driver=self.driver.id,
            start_date=date.today() - timedelta(days=60),
        ))[0]
        await first.update(end_date=date.today() - timedelta(days=1))
        await self.VehicleAssignment.create(
            vehicle=vehicle.id, driver=self.other_driver.id, start_date=date.today(),
        )

        history = await self.VehicleAssignment.filter(vehicle=vehicle.id).all()
        self.assertEqual(len(history), 2)
        self.assertEqual({a.driver_id for a in history}, {self.driver.id, self.other_driver.id})

    async def test_reassigning_an_assignment_moves_the_driver(self):
        vehicle = await self._vehicle()
        assignment = (await self.VehicleAssignment.create(
            vehicle=vehicle.id, driver=self.driver.id,
        ))[0]
        await assignment.update(driver=self.other_driver.id)

        self.assertEqual((await self._reload(vehicle)).driver_id, self.other_driver.id)


class TestContractState(FleetTestBase):
    async def _contract(self, vehicle, **vals):
        vals.setdefault("name", "Fleet Policy 001")
        vals.setdefault("contract_type", "Insurance")
        vals.setdefault("currency", self.currency.id)
        return (await self.VehicleContract.create(vehicle=vehicle.id, **vals))[0]

    async def _reload_contract(self, contract):
        return await self.VehicleContract.filter(id=contract.id).first()

    async def test_a_future_expiry_is_active(self):
        vehicle = await self._vehicle()
        contract = await self._contract(vehicle, end_date=date.today() + timedelta(days=90))
        self.assertEqual((await self._reload_contract(contract)).state, "Active")

    async def test_a_past_expiry_is_expired(self):
        vehicle = await self._vehicle()
        contract = await self._contract(vehicle, end_date=date.today() - timedelta(days=1))
        self.assertEqual((await self._reload_contract(contract)).state, "Expired")

    async def test_expiring_today_is_still_active(self):
        """A policy is good through its last day."""
        vehicle = await self._vehicle()
        contract = await self._contract(vehicle, end_date=date.today())
        self.assertEqual((await self._reload_contract(contract)).state, "Active")

    async def test_a_cancelled_contract_stays_cancelled(self):
        """A hand-set cancellation must not be undone by the date-derived state —
        a cancelled policy that reads Active would suppress its own renewal."""
        vehicle = await self._vehicle()
        contract = await self._contract(vehicle, end_date=date.today() + timedelta(days=90))
        await contract.action_cancel()
        await (await self._reload_contract(contract)).update(note="touched")

        self.assertEqual((await self._reload_contract(contract)).state, "Cancelled")

    async def test_reinstating_returns_to_what_the_date_says(self):
        vehicle = await self._vehicle()
        running = await self._contract(vehicle, end_date=date.today() + timedelta(days=90))
        lapsed = await self._contract(vehicle, end_date=date.today() - timedelta(days=3))
        for contract in (running, lapsed):
            await contract.action_cancel()
            await (await self._reload_contract(contract)).action_reinstate()
        self.assertEqual((await self._reload_contract(running)).state, "Active")
        self.assertEqual((await self._reload_contract(lapsed)).state, "Expired")

    async def test_a_contract_expires_when_today_passes_its_end_date(self):
        """The state is derived from end_date, which does not change as a contract runs
        out — so it read Active forever. The daily renewal sweep expires it."""
        vehicle = await self._vehicle()
        contract = await self._contract(vehicle, end_date=date.today() + timedelta(days=30))
        self.assertEqual((await self._reload_contract(contract)).state, "Active")

        # A month and a day later, as the daily cron sees it — the record never changed.
        with self.move_clock(days=31):
            await self.VehicleContract.run_renewal_reminders()
        self.assertEqual((await self._reload_contract(contract)).state, "Expired")

    async def test_renewing_rearms_the_reminder(self):
        """Otherwise a renewed policy never warns again."""
        vehicle = await self._vehicle()
        contract = await self._contract(vehicle, end_date=date.today() + timedelta(days=5))
        await contract.update(reminder_sent=True)

        await (await self._reload_contract(contract)).update(
            end_date=date.today() + timedelta(days=370)
        )
        self.assertFalse((await self._reload_contract(contract)).reminder_sent)

    async def test_an_explicit_reminder_flag_is_respected(self):
        vehicle = await self._vehicle()
        contract = await self._contract(vehicle, end_date=date.today() + timedelta(days=5))
        await contract.update(
            end_date=date.today() + timedelta(days=370), reminder_sent=True
        )
        self.assertTrue((await self._reload_contract(contract)).reminder_sent)


class TestRenewalReminders(FleetTestBase):
    async def _due_contract(self, vehicle, days_out=5):
        return (await self.VehicleContract.create(
            name="Expiring Policy", vehicle=vehicle.id, contract_type="Insurance",
            end_date=date.today() + timedelta(days=days_out),
            currency=self.currency.id,
        ))[0]

    async def _activities(self, vehicle):
        Activity = get_model("Activity")
        return await Activity.filter(model="Equipment", record=vehicle.id).all()

    async def test_an_imminent_expiry_raises_an_activity(self):
        user = await self.ensure_admin_user()
        vehicle = await self._vehicle(technician=user.id)
        contract = await self._due_contract(vehicle, days_out=5)

        raised = await self.VehicleContract.run_renewal_reminders()

        self.assertGreaterEqual(raised, 1)
        activities = await self._activities(vehicle)
        self.assertTrue(activities)
        self.assertEqual(activities[0].deadline, contract.end_date)

    async def test_a_distant_expiry_raises_nothing(self):
        user = await self.ensure_admin_user()
        vehicle = await self._vehicle(technician=user.id)
        await self._due_contract(vehicle, days_out=365)

        await self.VehicleContract.run_renewal_reminders()
        self.assertEqual(await self._activities(vehicle), [])

    async def test_the_reminder_is_not_raised_twice(self):
        """The cron runs daily; without the flag every vehicle would accumulate a
        duplicate to-do every single day until the policy expired."""
        user = await self.ensure_admin_user()
        vehicle = await self._vehicle(technician=user.id)
        await self._due_contract(vehicle, days_out=5)

        await self.VehicleContract.run_renewal_reminders()
        await self.VehicleContract.run_renewal_reminders()

        self.assertEqual(len(await self._activities(vehicle)), 1)

    async def test_the_reminder_goes_to_the_responsible_user(self):
        user = await self.ensure_admin_user()
        vehicle = await self._vehicle(technician=user.id)
        await self._due_contract(vehicle, days_out=3)

        await self.VehicleContract.run_renewal_reminders()

        activities = await self._activities(vehicle)
        self.assertEqual(activities[0].assigned_to_id, user.id)

    async def test_an_expired_contract_is_not_reminded(self):
        user = await self.ensure_admin_user()
        vehicle = await self._vehicle(technician=user.id)
        await self._due_contract(vehicle, days_out=-10)

        await self.VehicleContract.run_renewal_reminders()
        self.assertEqual(await self._activities(vehicle), [])


class TestVehicleModelCatalogue(FleetTestBase):
    async def test_vehicle_count_tracks_the_catalogue_entry(self):
        model = (await self.VehicleModel.create(name="Transit 350", brand="Ford"))[0]
        await self._vehicle(name="Van A", vehicle_model=model.id)
        await self._vehicle(name="Van B", vehicle_model=model.id)
        await self._vehicle(name="Unrelated Car")

        fresh = await self.VehicleModel.filter(id=model.id).first()
        await fresh.hydrate_calculated_fields(only_fields={"vehicle_count"})
        self.assertEqual(fresh.vehicle_count, 2)

    async def test_deleting_a_model_leaves_its_vehicles(self):
        """SET NULL — losing a catalogue entry must not delete real assets."""
        model = (await self.VehicleModel.create(name="Sprinter", brand="Mercedes"))[0]
        vehicle = await self._vehicle(vehicle_model=model.id)
        await model.delete()

        vehicle = await self._reload(vehicle)
        self.assertIsNotNone(vehicle)
        self.assertIsNone(vehicle.vehicle_model_id)
