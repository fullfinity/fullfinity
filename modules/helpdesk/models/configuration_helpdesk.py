from fullfinity.engine.base import *


class ConfigurationHelpdesk(Model):
    """Helpdesk settings, added to the base Configuration."""

    __inherit__ = "Configuration"

    helpdesk_auto_acknowledge = Boolean(
        default=True,
        description="Auto-acknowledge Email Tickets",
        hint="Send an automatic acknowledgement email when a ticket is created from inbound email.",
    )
    helpdesk_default_team = ManyToOne(
        "HelpdeskTeam",
        related_name="config_default_team",
        description="Default Team",
        on_delete="SET NULL",
        hint="Team applied to a ticket created without one (e.g. from a web form).",
    )
    helpdesk_reopen_window_days = Integer(
        default=7,
        description="Reopen Window (days)",
        hint=(
            "A customer reply within this many days of closing automatically reopens the "
            "ticket. After the window it stays closed and the reply is a follow-up."
        ),
    )
