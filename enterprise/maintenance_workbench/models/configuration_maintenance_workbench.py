# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConfigurationMaintenanceWorkbench(Model):
    """Workbench settings, added to the base Configuration and surfaced on the
    Maintenance Setup tab."""

    __inherit__ = "Configuration"

    maintenance_workbench_require_photos = Boolean(
        default=False,
        description="Require Proof Photos",
        company_scoped=True,
        groups=["maintenance_manager_group"],
        hint="A request cannot be closed from the Workbench until at least one proof photo is attached.",
    )
    maintenance_workbench_require_signature = Boolean(
        default=False,
        description="Require Technician Signature",
        company_scoped=True,
        groups=["maintenance_manager_group"],
        hint="A request cannot be closed from the Workbench until the technician has signed off.",
    )
