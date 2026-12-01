# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ContactAccounting(Model):
    """
    Extends Contact with accounting-specific follow-up fields.
    """

    __inherit__ = "Contact"

    followup_responsible = ManyToOne(
        "User",
        related_name="followup_contacts",
        description="Follow-Up Responsible",
        hint="Who follow-up activities for this customer are assigned to — overrides the company's Follow-Up Responsible setting",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )
    vendor_payment_method = ManyToOne(
        "PaymentMethod",
        related_name="vendors",
        on_delete="SET NULL",
        description="Pay By",
        hint="How this vendor is paid (ACH, check, …). Leave blank to use the bank journal's default.",
    )
