# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationHelpdesk(Model):
    """Helpdesk settings, added to the base Configuration."""

    __inherit__ = "Configuration"

    helpdesk_auto_acknowledge = Boolean(
        default=True,
        description="Auto-acknowledge Email Tickets",
        hint="Send an automatic acknowledgement email when a ticket is created from inbound email.",
        company_scoped=True, groups=["helpdesk_manager_group"],
    )
    # NOT company_scoped: resolved on paths with no logged-in user — inbound mail routing —
    # where there is no env.company_id to scope against, so it's a single system-wide
    # default. The chosen team also determines the new ticket's company. Keep it global; do
    # not company_scope it. (It was originally global for the public web form, which has since
    # been removed; inbound mail keeps the reason true, so this is not a leftover.)
    #
    # No `default=` and never pre-filled — a relational setting is an OVERRIDE, and a
    # constant default would make a deliberate "no override" unrepresentable. Blank resolves
    # at the consumption site (HelpdeskTeam.resolve_default), which is why the placeholder
    # tells the admin what blank actually does rather than leaving it looking unconfigured.
    helpdesk_default_team = ManyToOne(
        "HelpdeskTeam",
        related_name="config_default_team",
        description="Default Team",
        on_delete="SET NULL",
        hint=(
            "The team a ticket raised from the portal's New Ticket form goes to. Leave blank "
            "to resolve automatically."
        ),
        groups=["helpdesk_manager_group"],
    )
    helpdesk_reopen_window_days = Integer(
        default=7,
        description="Reopen Window (days)",
        hint=(
            "A customer reply within this many days of closing automatically reopens the "
            "ticket. After the window it stays closed and the reply is a follow-up."
        ),
        company_scoped=True, groups=["helpdesk_manager_group"],
    )
    # Install-on-toggle switch: declaring installs_app is all that's needed — the base
    # Configuration mirrors the switch from real install state and installs/uninstalls
    # on save. See modules/inventory/models/configuration_inventory.py for the pattern.
    enable_live_chat = Boolean(
        installs_app="helpdesk_livechat",
        description="Live Chat",
        hint="Add a website live-chat widget that routes visitor conversations to Helpdesk agents.",
        groups=["helpdesk_manager_group"],
    )
