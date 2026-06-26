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
    )
    inventory_use_lots = Boolean(
        default=False, description="Use Lots/Serial Numbers", hint="Enable lot and serial number tracking on products"
    )
    inventory_use_expiration_dates = Boolean(
        default=False,
        description="Track Expiry Dates",
        hint="Track expiration, manufacturing, alert and removal dates on lots",
    )
    inventory_use_packages = Boolean(
        default=False, description="Use Packages", hint="Enable package tracking for grouping products"
    )
    inventory_use_packaging = Boolean(
        default=False,
        description="Use Product Packaging",
        hint="Enable product packaging (e.g., boxes, pallets) for bulk handling",
    )
    inventory_use_multi_warehouses = Boolean(
        default=False,
        description="Use Multi-Warehouses",
        hint="Enable multiple warehouses. When disabled, a single default warehouse is used.",
    )
    inventory_use_routes = Boolean(
        default=False,
        description="Use Routes",
        hint="Enable advanced warehouse routing with push/pull triggers and storage rules",
    )
    inventory_use_batch_picking = Boolean(
        default=False,
        description="Use Batch Picking",
        hint="Enable batch picking, wave scheduling, and pick line management",
    )
    inventory_allow_partial_reservation = Boolean(
        default=True,
        description="Allow Partial Reservation",
        hint="When enabled, transfers can proceed with partial stock. When disabled, transfers require full stock before proceeding to Ready state.",
    )
    inventory_auto_reserve_on_confirm = Boolean(
        default=True,
        description="Auto-Reserve on Order Confirmation",
        hint="When enabled, confirming a sale order immediately attempts stock reservation on the delivery. When disabled, the delivery is created in Waiting state — reserve manually or via the scheduled job.",
    )
    inventory_allow_backorders = Boolean(
        default=True,
        description="Allow Backorders",
        hint="When enabled, partially validated transfers create a backorder for the remaining quantity. When disabled, undelivered quantities are dropped.",
    )
    inventory_auto_reserve_cron = Boolean(
        default=True,
        description="Auto-Reserve Waiting Transfers (Scheduled)",
        hint="Daily scheduled job that attempts to reserve stock for Waiting and partially-reserved outbound transfers.",
    )
