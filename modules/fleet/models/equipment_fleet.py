# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *
from fullfinity.engine.utils import is_zero, round_money


class EquipmentFleet(Model):
    """Turns the shared Equipment asset into a *vehicle* when `is_vehicle` is set.

    There is exactly one record per physical vehicle — the same Equipment row the
    Maintenance app services. Fleet contributes the operating layer (fuel, drivers,
    contracts) and its cost analytics; servicing, meters and preventive plans come
    for free from Maintenance because a vehicle *is* an Equipment. The odometer is
    the Equipment meter (`meter_reading` / `meter_readings`), so meter-based
    preventive plans work with no extra machinery here."""

    __inherit__ = "Equipment"

    is_vehicle = Boolean(
        default=False,
        index=True,
        description="Is Vehicle",
        hint="Marks this asset as a fleet vehicle. Set automatically when created from the Fleet app.",
    )

    # --- identity ---
    license_plate = Char(max_length=32, description="License Plate", index=True)
    vin = Char(max_length=64, description="VIN / Chassis No.")
    vehicle_model = ManyToOne(
        "VehicleModel",
        related_name="vehicles",
        on_delete="SET NULL",
        description="Model",
        hint="Make & model from the catalogue; seeds fuel type, transmission and seats.",
    )
    # Editable computes seeded from the model (`compute_model_specs`): picking a model fills
    # them in on every path, a value the caller gives stands, and only choosing another
    # model seeds them again.
    fuel_type = Selection(
        choices=["Diesel", "Petrol", "Electric", "Hybrid", "LPG", "CNG"],
        description="Fuel Type",
        calculate="compute_model_specs",
        store=True,
        readonly=False,
    )
    transmission = Selection(
        choices=["Manual", "Automatic"],
        description="Transmission",
        calculate="compute_model_specs",
        store=True,
        readonly=False,
    )
    model_year = Integer(nullable=True, description="Model Year")
    seats = Integer(
        nullable=True,
        description="Seats",
        calculate="compute_model_specs",
        store=True,
        readonly=False,
    )
    color = Char(max_length=32, description="Colour")

    # --- custody & ownership ---
    driver = ManyToOne(
        "Contact",
        related_name="driven_vehicles",
        on_delete="SET NULL",
        description="Driver",
        hint="Current driver. Maintained from the assignment history.",
        filter="Q(entity_type='Person')",
    )
    acquisition = Selection(
        choices=["Owned", "Leased", "Financed"],
        default="Owned",
        description="Acquisition",
    )
    registration_date = Date(description="First Registration")

    # --- operating records ---
    fuel_logs = OneToMany("FuelLog", related_name="vehicle", description="Fuel Logs")
    assignments = OneToMany(
        "VehicleAssignment", related_name="vehicle", description="Driver History"
    )
    contracts = OneToMany(
        "VehicleContract", related_name="vehicle", description="Contracts & Renewals"
    )

    # --- computed cost analytics ---
    total_fuel_cost = Monetary(
        default=0.0,
        description="Fuel Cost",
        currency_field="currency",
        calculate="compute_fleet_costs",
        store=False,
    )
    distance_covered = Float(
        default=0.0,
        description="Distance Covered",
        calculate="compute_fleet_costs",
        store=False,
        hint="Odometer span across recorded fuel entries.",
    )
    cost_per_km = Monetary(
        default=0.0,
        description="Fuel Cost / Distance",
        currency_field="currency",
        calculate="compute_fleet_costs",
        store=False,
        hint="Fuel spend over distance covered — the running cost per unit distance.",
    )
    total_contract_cost = Monetary(
        default=0.0,
        description="Contract Cost",
        currency_field="currency",
        calculate="compute_fleet_costs",
        store=False,
        hint="Incurred lease/loan/insurance/registration cost to date, amortized "
        "over each contract's recurrence.",
    )
    total_cost_of_ownership = Monetary(
        default=0.0,
        description="Total Cost of Ownership",
        currency_field="currency",
        calculate="compute_fleet_costs",
        store=False,
        hint="Fuel + incurred contract cost to date. Excludes depreciation "
        "(Fleet Accounting) and service labour/parts (not yet costed).",
    )
    fuel_log_count = Integer(
        default=0, description="Fuel Entries", aggregate=Count("fuel_logs"), store=False
    )
    contract_count = Integer(
        default=0, description="Contracts", aggregate=Count("contracts"), store=False
    )
    next_renewal_date = Date(
        description="Next Renewal",
        calculate="compute_next_renewal",
        store=False,
        hint="Soonest upcoming contract expiry or warranty end.",
    )

    # ------------------------------------------------------------------ defaults
    @Model.calculate("vehicle_model")
    async def compute_model_specs(self):
        """What the catalogue model states: its fuel type, transmission and seats. A spec the
        model leaves blank keeps the vehicle's own."""
        await self.fetch_related("vehicle_model")
        for vehicle in self:
            model = vehicle.vehicle_model
            vehicle.fuel_type = (model.fuel_type if model else None) or vehicle.fuel_type
            vehicle.transmission = (model.transmission if model else None) or vehicle.transmission
            vehicle.seats = (model.seats if model else None) or vehicle.seats

    async def _default_get(cls, context: dict = None) -> dict:
        """A vehicle's odometer counts in the Distance Unit chosen in Fleet → Setup."""
        defaults = await super()._default_get(context)
        if (context or {}).get("default_is_vehicle") and not defaults.get("meter_unit"):
            defaults["meter_unit"] = await get_model("Configuration").get_config("fleet_distance_unit")
        return defaults

    async def create(cls, records):
        """A new vehicle counts in the Distance Unit, and lands in its model's Default
        Category — both only when the caller didn't say."""
        model_ids = {
            (vals["vehicle_model"].id if isinstance(vals["vehicle_model"], Model) else vals["vehicle_model"])
            for vals in records
            if vals.get("is_vehicle") and vals.get("vehicle_model")
        }
        categories = {
            m.id: m.category_id
            for m in await get_model("VehicleModel").filter(id__in=list(model_ids)).include_archived().all()
        } if model_ids else {}
        for vals in records:
            if not vals.get("is_vehicle"):
                continue
            if not vals.get("meter_unit"):
                vals["meter_unit"] = await get_model("Configuration").get_config("fleet_distance_unit")
            model = vals.get("vehicle_model")
            model_id = model.id if isinstance(model, Model) else model
            if not vals.get("category") and categories.get(model_id):
                vals["category"] = categories[model_id]
        return await super().create(records)

    @Model.calculate()
    async def compute_fleet_costs(self):
        FuelLog = get_model("FuelLog")
        Contract = get_model("VehicleContract")
        await self.fetch_related("currency")  # totals are stated to each record's currency step
        for record in self:
            if not record.id:
                record.total_fuel_cost = 0.0
                record.distance_covered = 0.0
                record.cost_per_km = 0.0
                record.total_contract_cost = 0.0
                record.total_cost_of_ownership = 0.0
                continue
            logs = await FuelLog.filter(vehicle=record).order_by("odometer ASC").all()
            fuel = sum(log.total for log in logs)
            odos = [log.odometer for log in logs if log.odometer]
            distance = (max(odos) - min(odos)) if len(odos) >= 2 else 0.0

            contracts = await Contract.filter(vehicle=record).all()
            today = await company_today(record.company_id)
            contract_cost = sum(self._contract_incurred(c, today) for c in contracts)

            record.total_fuel_cost = fuel
            record.distance_covered = distance
            record.cost_per_km = (fuel / distance) if not is_zero(distance, digits=2) else 0.0  # km, not money
            record.total_contract_cost = round_money(contract_cost, record.currency)
            record.total_cost_of_ownership = round_money(fuel + contract_cost, record.currency)

    # Approximate calendar length of one billing period, in days.
    _RECURRENCE_DAYS = {"Monthly": 30.44, "Quarterly": 91.31, "Yearly": 365.25}

    def _contract_incurred(self, contract, today):
        """Cost incurred on a contract so far: the full amount for a one-time cost,
        else the per-period amount times the number of periods elapsed from its start
        up to `today` — the vehicle's company's — or its end date, whichever is sooner."""
        amount = contract.amount
        if not amount:
            return 0.0
        if contract.recurrence == "One-time" or not contract.start_date:
            return amount
        as_of = min(contract.end_date, today) if contract.end_date else today
        elapsed_days = (as_of - contract.start_date).days
        if elapsed_days <= 0:
            return 0.0
        period_days = self._RECURRENCE_DAYS.get(contract.recurrence)
        if not period_days:
            return amount
        return amount * (elapsed_days / period_days)

    @Model.calculate()
    async def compute_next_renewal(self):
        """Whichever comes first: a contract's end or the warranty's expiry.

        The contract half is one grouped query for the page (the earliest active end date per
        vehicle); the warranty sits on the vehicle already. Not a `Min()` aggregate on the
        field itself, because the answer is the smaller of that and a column of this model.
        """
        records = [record for record in self]
        for record in records:
            record.next_renewal_date = None
        ids = [record.id for record in records if record.id]
        if not ids:
            return

        soonest = {
            row["vehicle__id"]: row.get("ends")
            for row in await get_model("VehicleContract")
            .filter(vehicle__in=ids, state="Active", end_date__isnull=False)
            .order_by()
            .annotate(ends=Min("end_date"))
            .group_by("vehicle__id")
            .all()
        }
        for record in records:
            dates = [d for d in (soonest.get(record.id), record.warranty_expiration) if d]
            record.next_renewal_date = min(dates) if dates else None
