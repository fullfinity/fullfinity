# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationTimesheet(Model):
    """Timesheet settings."""

    __inherit__ = "Configuration"

    # Install-on-toggle switch: declaring installs_app is all that's needed — the base
    # Configuration mirrors the switch from real install state on load and installs the
    # module on save.
    #
    # Approval is deliberately opt-in. Turning it on adds a submit/approve step and makes
    # unapproved time un-billable; leaving it off keeps time recording exactly as it was, so
    # an existing install never silently stops being able to invoice logged hours.
    timesheet_require_approval = Boolean(
        installs_app="timesheet_approval",
        description="Timesheet Approval",
        hint=(
            "Staff submit their time and a timesheet manager approves it. Approved time is "
            "frozen, and only approved time can be billed."
        ),
    )
