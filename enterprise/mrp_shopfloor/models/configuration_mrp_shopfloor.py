from fullfinity.engine.base import *


class ConfigurationMrpShopfloor(Model):
    """Feature gate for the shop-floor operator kiosk. Off ⇒ the Shop Floor menu is
    hidden; manufacturing behaves exactly as before. Pure UI — the kiosk only drives
    the existing work-order state machine, so toggling it changes nothing on the data."""

    __inherit__ = "Configuration"

    mrp_use_shopfloor = Boolean(
        default=False,
        description="Shop Floor",
        hint="Show the fullscreen operator kiosk for driving work orders at a work center.",
    )
