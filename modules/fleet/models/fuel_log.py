# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *


class FuelLog(Model):
    """A refuel/charge event for a vehicle. Feeds fuel-spend and cost-per-distance
    analytics. When it carries an odometer reading it appends an Equipment meter
    reading, so the vehicle's odometer — and its meter-based preventive plans — stay
    current without a second data-entry step."""

    _verbose_name = "Fuel Log"
    _order_by = ["date DESC", "id DESC"]

    vehicle = ManyToOne(
        "Equipment",
        related_name="fuel_logs",
        required=True,
        on_delete="CASCADE",
        description="Vehicle",
        searchable=True,
    )
    # A refuel belongs to its vehicle's company. Without this a fuel log carried no company
    # at all, so every company's fuel spend was visible to every other.
    company = ManyToOne(
        "Company",
        related_name="fuel_logs",
        description="Company",
        related_field="vehicle__company",
        store=False,
        on_delete="SET NULL",
    )
    date = Date(default=lambda self: company_today(), required=True, description="Date")
    odometer = Float(default=0.0, description="Odometer")
    # Suffixed with the log's own unit (Liters/Gallons/kWh) — a bare "48" reads
    # differently for a diesel van and an EV.
    quantity = Float(default=0.0, precision=2, description="Quantity", suffix_field="unit")
    unit = Selection(
        choices=["Liters", "Gallons", "kWh"],
        default=lambda self: self._default_unit(),
        description="Unit",
    )
    price_per_unit = Monetary(
        default=0.0, description="Price / Unit", currency_field="currency"
    )
    total = Monetary(
        default=0.0,
        description="Total",
        currency_field="currency",
        calculate="compute_total",
        store=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="fuel_logs",
        on_delete="RESTRICT",
        default=lambda self: self._default_currency(),
        description="Currency",
    )
    fuel_type = Selection(
        choices=["Diesel", "Petrol", "Electric", "Hybrid", "LPG", "CNG"],
        description="Fuel Type",
    )
    vendor = ManyToOne(
        "Contact",
        related_name="fuel_logs",
        on_delete="SET NULL",
        description="Station / Vendor",
        filter="Q(is_vendor=True) & Q(entity_type__neq='Address')",
    )
    driver = ManyToOne(
        "Contact",
        related_name="fuel_logs",
        on_delete="SET NULL",
        description="Driver",
        filter="Q(entity_type='Person')",
        searchable=True,
    )
    note = Text(description="Notes")

    async def get_display_name(self):
        # No name of its own — identify by vehicle and date.
        for record in self:
            await record.fetch_related("vehicle")
            vehicle_name = record.vehicle.name if record.vehicle else ""
            date_str = readable_date(record.date) if record.date else ""
            record.display_name = " - ".join(p for p in (vehicle_name, date_str) if p) or str(record.id)

    async def _default_unit(self):
        """A new entry starts in the Default Fuel Unit (Fleet → Setup)."""
        return await get_model("Configuration").get_config("fleet_fuel_unit") or "Liters"

    async def _default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.calculate("quantity", "price_per_unit")
    async def compute_total(self):
        for record in self:
            record.total = record.quantity * record.price_per_unit

    async def create(cls, records):
        result = await super().create(records)
        for log in result:
            await log._sync_odometer()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "odometer" in vals or "date" in vals:
            for log in records:
                await log._sync_odometer()
        return result

    async def _sync_odometer(self):
        """Mirror the fuel entry's odometer into the vehicle's meter log so
        meter-based preventive plans see it. No-op when no odometer was captured."""
        if not self.odometer or self.odometer <= 0:
            return
        # Auto-log Odometer from Fuel (Fleet → Setup). Off, the reading stays on the fuel
        # entry for the cost-per-distance figures and the odometer is kept by hand.
        if not await get_model("Configuration").get_config("fleet_autolog_odometer"):
            return
        await self.fetch_related("vehicle")
        vehicle = self.vehicle
        if not vehicle:
            return
        Reading = get_model("EquipmentMeterReading")
        existing = await Reading.filter(
            equipment=vehicle, date=self.date, value=self.odometer
        ).first()
        if existing:
            return
        await Reading.create(equipment=vehicle.id, date=self.date, value=self.odometer)
