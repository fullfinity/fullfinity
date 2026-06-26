from fullfinity.engine.base import *


class ConfigurationQuality(Model):
    """Adds the quality feature gate to Configuration. When off, no checks are generated and
    transfers validate exactly as before; menus are hidden via ``visible_setting``."""

    __inherit__ = "Configuration"

    quality_use_control = Boolean(
        default=False,
        description="Quality Control",
        hint="Generate quality checks when goods reach a control location and gate their "
        "release on inspection.",
    )
