# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConfigurationBarcodePicking(Model):
    """Extend Configuration with the barcode picking sub-settings.

    The feature itself is enabled by installing this module — the "Barcode Picking"
    install toggle lives on the Inventory configuration. Only genuine sub-settings
    (camera scanning) belong here.
    """

    __inherit__ = "Configuration"

    barcode_camera_scanning = Boolean(
        default=True,
        description="Camera Scanning",
        hint="Allow scanning with the device camera (in addition to a hardware wedge scanner). "
        "Uses the browser's barcode detector where available.",
        groups=["inventory_manager_group"],
    )
