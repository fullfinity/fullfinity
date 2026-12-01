# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class VehicleModel(Model):
    """A make & model in the vehicle catalogue (e.g. Ford Transit 350). Seeds a new
    vehicle's fuel type and seat count so data-entry stays consistent."""

    _verbose_name = "Vehicle Model"
    _order_by = ["brand ASC", "name ASC"]

    name = Char(max_length=128, required=True, description="Model", hint="e.g. Transit 350")
    brand = Char(max_length=64, description="Make", hint="e.g. Ford")
    active = Boolean(default=True, description="Active")
    fuel_type = Selection(
        choices=["Diesel", "Petrol", "Electric", "Hybrid", "LPG", "CNG"],
        description="Fuel Type",
    )
    transmission = Selection(
        choices=["Manual", "Automatic"],
        description="Transmission",
    )
    seats = Integer(nullable=True, description="Seats")
    category = ManyToOne(
        "EquipmentCategory",
        related_name="vehicle_models",
        on_delete="SET NULL",
        description="Default Category",
    )
    note = Text(description="Notes")

    vehicle_count = Integer(
        default=0, description="Vehicles", aggregate=Count("vehicles"), store=False
    )
