from fullfinity.engine.base import *


class ConfigurationMrpPlm(Model):
    """Feature gate for engineering change control. Off ⇒ PLM menus are hidden and
    BOMs behave exactly as before (the find_bom override is a strict superset, so
    resolution is unchanged when no effectivity/version data is present)."""

    __inherit__ = "Configuration"

    mrp_use_eco = Boolean(
        default=False,
        description="Engineering Changes",
        hint="Version BOMs and route changes through Engineering Change Orders (ECO).",
    )
