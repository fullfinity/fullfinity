from fullfinity.engine.base import *


class ConfigurationMrpAps(Model):
    """Feature gate for advanced scheduling. Off ⇒ the APS menus are hidden and the
    base greedy scheduler runs exactly as today; the optional solver never loads
    (it is imported lazily, only inside a scenario solve)."""

    __inherit__ = "Configuration"

    mrp_use_aps = Boolean(
        default=False,
        description="Advanced Scheduling",
        hint="Optimize and propose a leveled finite-capacity schedule (planner applies).",
    )
