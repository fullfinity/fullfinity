from fullfinity.engine.base import *


class ConfigurationMrpQuality(Model):
    """Feature gate for manufacturing quality checks. Off ⇒ work-order/MO transitions behave
    exactly as before (the inventory gate still works from the ``quality`` module)."""

    __inherit__ = "Configuration"

    mrp_use_quality = Boolean(
        default=False,
        description="Manufacturing Quality",
        hint="Generate quality checks on work orders and gate completion on inspection.",
    )
