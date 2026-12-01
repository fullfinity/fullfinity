# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class PurchaseOrderTender(Model):
    """Link an RFQ/PO back to the tender it was fanned out from."""

    __inherit__ = "PurchaseOrder"

    tender = ManyToOne(
        "Tender",
        related_name="rfqs",
        description="Tender",
        on_delete="SET NULL",
        hint="The competitive tender this RFQ belongs to, if any.",
    )
