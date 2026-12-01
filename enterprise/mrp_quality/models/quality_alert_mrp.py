# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class QualityAlertMrp(Model):
    """Adds manufacturing sources to a non-conformance alert."""

    __inherit__ = "QualityAlert"

    work_order = ManyToOne(
        "WorkOrder",
        related_name="quality_alerts",
        description="Work Order",
        on_delete="SET NULL",
    )
    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="quality_alerts",
        description="Manufacturing Order",
        on_delete="SET NULL",
    )
