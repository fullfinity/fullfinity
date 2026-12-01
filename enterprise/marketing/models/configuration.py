# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConfigurationMarketing(Model):
    """Marketing automation settings on the Configuration form (Marketing tab)."""

    __inherit__ = "Configuration"

    marketing_default_enrol_mode = Selection(
        choices=["On Creation", "On Save (enters filter)", "Manual", "Scheduled Scan"],
        default="Scheduled Scan",
        description="Default Enrolment Mode",
        groups=["marketing_manager_group"],
    )
