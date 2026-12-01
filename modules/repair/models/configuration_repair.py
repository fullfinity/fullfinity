# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationRepair(Model):
    """Repair settings, added to the base Configuration and surfaced on the Repairs
    Setup tab."""

    __inherit__ = "Configuration"

    repair_default_warehouse = ManyToOne(
        "Warehouse",
        related_name="config_repair_default",
        description="Default Repair Warehouse",
        on_delete="SET NULL",
        hint="Warehouse whose stock supplies spare parts, and whose Repairs "
        "consumption location parts are consumed into, when a repair order does not "
        "specify one.",
        company_scoped=True,
        groups=["repair_manager_group"],
        # Blank RESOLVES to the company's main warehouse — the same answer
        # `Warehouse.default_for` gives a new repair when this is left blank.
        default=lambda self: get_model("Warehouse").main_for_company(env_ctx.get().company_id),
    )
    repair_invoice_labor = Boolean(
        default=True,
        description="Bill Labor by Default",
        hint="New labor lines are marked billable by default. Turn off for shops that "
        "recover labor another way (e.g. a flat service fee).",
        company_scoped=True,
        groups=["repair_manager_group"],
    )
