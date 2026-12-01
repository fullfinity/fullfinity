# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationMaintenanceBridge(Model):
    """Spare-parts settings, added to the base Configuration."""

    __inherit__ = "Configuration"

    maintenance_default_warehouse = ManyToOne(
        "Warehouse",
        related_name="config_maintenance_default_warehouse",
        description="Parts Warehouse",
        on_delete="SET NULL",
        hint="Warehouse spare parts are drawn from.",
        # Per company: a warehouse belongs to one company, so one database-wide value left
        # every other company unable to choose its own.
        company_scoped=True,
        groups=["maintenance_manager_group"],
        # Blank RESOLVES to the company's main warehouse — the same answer
        # `Warehouse.default_for` gives a maintenance request when this is left blank.
        default=lambda self: get_model("Warehouse").main_for_company(env_ctx.get().company_id),
    )
