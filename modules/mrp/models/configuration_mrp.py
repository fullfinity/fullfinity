from fullfinity.engine.base import *


class ConfigurationMrp(Model):
    """MRP Configuration - extends base Configuration with manufacturing settings."""

    __inherit__ = "Configuration"

    mrp_use_work_orders = Boolean(
        default=False,
        description="Work Orders",
        hint="Enable multi-step manufacturing with work centers and operations.",
    )
    mrp_use_unbuild = Boolean(
        default=False,
        description="Unbuild Orders",
        hint="Allow disassembling finished products back into components.",
    )
    mrp_use_byproducts = Boolean(
        default=False,
        description="By-Products",
        hint="Allow defining secondary outputs on Bills of Materials.",
    )
    mrp_check_material_availability = Boolean(
        default=False,
        description="Check Material Availability",
        hint="Block producing a manufacturing order until its components are fully reserved.",
    )
