from fullfinity.engine.base import *


class ConfigurationCsat(Model):
    """CSAT setting, added to the base Configuration (enterprise add-on)."""

    __inherit__ = "Configuration"

    helpdesk_rating_on_close = Boolean(
        default=True,
        description="Request a Rating on Close",
        hint="Invite the customer to rate their support when a ticket is closed.",
    )
