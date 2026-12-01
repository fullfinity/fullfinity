# SPDX-License-Identifier: Apache-2.0
"""Fleet → Setup settings reach the records they describe, and a vehicle model seeds its
vehicle. Distance Unit, Default Fuel Unit and Auto-log Odometer from Fuel were on the
settings form and read by nothing; a vehicle model's hint promised it "seeds fuel type and
seats" and nothing did.

Run with:
    ./fullfinity-server -c config.yaml test --module fleet -k test_fleet_settings
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import set_param

from fullfinity.modules.fleet.tests.test_fleet_operations import FleetTestBase


class TestFleetSettings(FleetTestBase):
    async def test_a_new_vehicle_counts_in_the_distance_unit(self):
        await set_param("fleet_distance_unit", "mi")
        vehicle = await self._vehicle(name="Miles van")
        self.assertEqual(vehicle.meter_unit, "mi")
        defaults = await self.Equipment._default_get({"default_is_vehicle": True})
        self.assertEqual(defaults.get("meter_unit"), "mi")

    async def test_a_given_odometer_unit_stands(self):
        await set_param("fleet_distance_unit", "mi")
        vehicle = await self._vehicle(name="Hours loader", meter_unit="Hours")
        self.assertEqual(vehicle.meter_unit, "Hours")

    async def test_a_new_fuel_entry_starts_in_the_default_fuel_unit(self):
        await set_param("fleet_fuel_unit", "kWh")
        vehicle = await self._vehicle(name="EV")
        log = await self._fuel(vehicle, odometer=0.0)
        self.assertEqual(log.unit, "kWh")

    async def test_auto_log_off_keeps_the_odometer_out_of_the_meter(self):
        await set_param("fleet_autolog_odometer", "false")
        vehicle = await self._vehicle(name="Manual meter van")
        await self._fuel(vehicle, odometer=12500.0)
        readings = await get_model("EquipmentMeterReading").filter(equipment=vehicle.id).all()
        self.assertEqual(readings, [])

    async def test_a_vehicle_model_seeds_its_specs(self):
        category = await get_model("EquipmentCategory").filter().first()
        model = (await self.VehicleModel.create(
            name="Transit 350", brand="Ford", fuel_type="Diesel", transmission="Manual",
            seats=3, category=category.id if category else None,
        ))[0]
        vehicle = await self._vehicle(name="Seeded van", vehicle_model=model.id)
        self.assertEqual(vehicle.fuel_type, "Diesel")
        self.assertEqual(vehicle.transmission, "Manual")
        self.assertEqual(vehicle.seats, 3)
        if category:
            self.assertEqual(vehicle.category_id, category.id)

    async def test_a_given_spec_stands_over_the_model(self):
        model = (await self.VehicleModel.create(name="Leaf", fuel_type="Electric", seats=5))[0]
        vehicle = await self._vehicle(name="Converted", vehicle_model=model.id, fuel_type="Hybrid")
        self.assertEqual(vehicle.fuel_type, "Hybrid")
        self.assertEqual(vehicle.seats, 5)
