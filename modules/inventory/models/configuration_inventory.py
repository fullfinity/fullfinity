# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationInventory(Model):
    """
    Inventory Configuration - extends base Configuration to add inventory feature flags.

    All feature flags are stored in Params (global) since they control
    system-wide operational behavior, not per-company preferences.
    """

    __inherit__ = "Configuration"

    # Inventory Feature Flags - stored in Params (global)
    inventory_use_multi_locations = Boolean(
        default=False,
        description="Use Multi-Locations",
        hint="Enable source and destination locations on transfer lines",
        groups=["inventory_manager_group"],
    )
    inventory_use_lots = Boolean(
        default=False, description="Use Lots/Serial Numbers", hint="Enable lot and serial number tracking on products",
        groups=["inventory_manager_group"],
    )
    inventory_use_expiration_dates = Boolean(
        default=False,
        description="Track Expiry Dates",
        hint="Track expiration, manufacturing, alert and removal dates on lots",
        groups=["inventory_manager_group"],
    )
    # Blank is a real answer here, not an unset landmine: the alert then goes to every
    # Inventory Manager (`Lot.run_expiry_alerts`). A person, not a resolver — there is no
    # one record a blank should mean.
    inventory_expiry_alert_user = ManyToOne(
        "User",
        related_name="config_inventory_expiry_alerts",
        description="Expiry Alerts To",
        hint="Who gets a to-do when a lot with stock left reaches its alert date",
        on_delete="SET NULL",
        company_scoped=True,
        groups=["inventory_manager_group"],
    )
    inventory_use_packages = Boolean(
        default=False, description="Use Packages", hint="Enable package tracking for grouping products",
        groups=["inventory_manager_group"],
    )
    inventory_use_packaging = Boolean(
        default=False,
        description="Use Product Packaging",
        hint="Enable product packaging (e.g., boxes, pallets) for bulk handling",
        groups=["inventory_manager_group"],
    )
    inventory_use_multi_warehouses = Boolean(
        default=False,
        description="Use Multi-Warehouses",
        hint="Enable multiple warehouses. When disabled, a single default warehouse is used.",
        groups=["inventory_manager_group"],
    )
    inventory_use_routes = Boolean(
        default=False,
        description="Use Routes",
        hint="Enable advanced warehouse routing with push/pull triggers and storage rules",
        groups=["inventory_manager_group"],
    )
    inventory_use_batch_picking = Boolean(
        default=False,
        description="Use Batch Picking",
        hint="Enable batch picking, wave scheduling, and pick line management",
        groups=["inventory_manager_group"],
    )
    inventory_auto_reserve_on_confirm = Boolean(
        default=True,
        description="Auto-Reserve on Order Confirmation",
        hint="When enabled, confirming a sale order immediately attempts stock reservation on the delivery. When disabled, the delivery is created in Waiting state — reserve manually or via the scheduled job.",
        groups=["inventory_manager_group"],
    )
    inventory_auto_reserve_cron = Boolean(
        default=True,
        description="Auto-Reserve Waiting Transfers",
        hint="Reserve stock for waiting transfers the moment it arrives (a receipt, a finished "
        "manufacturing order), most urgent first, and once a day for anything still short. Stock "
        "assigned to an order on the Allocation screen goes to it either way.",
        groups=["inventory_manager_group"],
    )

    # Cycle counting: count a few bins every day instead of everything once a year. Off is
    # a legitimate permanent choice (a small stockroom counted in an afternoon).
    inventory_cycle_counting = Boolean(
        default=False,
        description="Cycle Counting",
        hint="Count a few bins every day, chosen by what is due, instead of stopping for a full count",
        groups=["inventory_manager_group"],
    )
    inventory_count_days_top = Integer(
        default=30,
        description="Top Products",
        hint="Days between counts of the products that move the most value or are picked most",
        groups=["inventory_manager_group"],
    )
    inventory_count_days_regular = Integer(
        default=90,
        description="Regular Products",
        hint="Days between counts of the products in between",
        groups=["inventory_manager_group"],
    )
    inventory_count_days_slow = Integer(
        default=365,
        description="Slow Products",
        hint="Days between counts of everything else",
        groups=["inventory_manager_group"],
    )

    async def action_save(self):
        # Rank the products the moment cycle counting is switched on, rather than leaving
        # every product in the Slow group until the weekly job first runs.
        was_on = await self.get_config("inventory_cycle_counting")
        result = await super().action_save()
        if self.inventory_cycle_counting and not was_on:
            await enqueue(
                get_model("Product").classify_for_cycle_counting,
                key="inventory_cycle_count_groups", as_system=True,
            )
        return result

    # Install-on-toggle switches: declaring installs_app is all that's needed — the base
    # Configuration mirrors the switch from real install state on load and installs/
    # uninstalls the app on save (enabling an enterprise app while unlicensed raises
    # LicenseError -> UpgradeDialog from the install path). No override here.
    enable_shipping_methods = Boolean(
        installs_app="shipping",
        description="Shipping Methods",
        hint="Install shipping methods and delivery carriers, available on sales orders and the online store",
    )
    enable_barcode_picking = Boolean(
        installs_app="barcode_picking",
        description="Barcode Picking",
        hint="Fullscreen barcode scanner app for receive, deliver, internal and putaway flows.",
    )
    enable_quality_control = Boolean(
        installs_app="quality",
        description="Quality Control",
        hint="Generate quality checks when goods reach a control location and gate their release on inspection.",
    )
    enable_landed_costs = Boolean(
        installs_app="landed_cost",
        description="Landed Costs",
        hint="Allocate freight, duty and handling onto received goods so product cost reflects true landed value.",
    )
