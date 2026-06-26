from fullfinity.engine.base import *


class ConfigurationMrpCapacity(Model):
    """Feature gate for capacity planning. Off ⇒ the load board / capacity menus are
    hidden and the rough-cut capacity check stays inert (the base planning confirm
    behaves exactly as before). The check only ever *warns* — it never blocks."""

    __inherit__ = "Configuration"

    mrp_use_capacity_planning = Boolean(
        default=False,
        description="Capacity Planning",
        hint="Show the work-center load board and warn when planned orders would overload capacity.",
    )
