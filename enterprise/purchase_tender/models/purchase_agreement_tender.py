# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class PurchaseAgreementTender(Model):
    """Link a blanket agreement back to the tender it was awarded from."""

    __inherit__ = "PurchaseAgreement"

    tender = ManyToOne(
        "Tender",
        related_name="agreements",
        description="Tender",
        on_delete="SET NULL",
        hint="The competitive tender whose winning quote this agreement holds the vendor to.",
    )
