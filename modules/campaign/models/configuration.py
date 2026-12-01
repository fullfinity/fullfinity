# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationCampaign(Model):
    """Campaign settings on the Configuration form (Campaigns tab). Simple flags/strings
    live in Params (global); nothing here is license-gated — sending is free."""

    __inherit__ = "Configuration"

    campaign_from_name = Char(
        max_length=255, description="Default From Name", hint="Default sender name for new campaigns",
        groups=["campaign_manager_group"],
    )
    campaign_from_email = Char(
        max_length=255, description="Default From Email", hint="Default sender address for new campaigns",
        groups=["campaign_manager_group"],
    )
    campaign_reply_to = Char(max_length=255, description="Default Reply-To", groups=["campaign_manager_group"])
    campaign_double_opt_in = Boolean(
        default=False,
        description="Double Opt-in",
        hint="Require email confirmation before a public signup becomes an active subscriber",
        groups=["campaign_manager_group"],
    )
    campaign_auto_suppress_bounce = Boolean(
        default=True,
        description="Auto-suppress Hard Bounces",
        hint="Add an address to the suppression list after repeated hard bounces",
        groups=["campaign_manager_group"],
    )
    campaign_bounce_threshold = Integer(
        default=3, description="Bounce Threshold", hint="Hard bounces before an address is auto-suppressed",
        groups=["campaign_manager_group"],
    )
