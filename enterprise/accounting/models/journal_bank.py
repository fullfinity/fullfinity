# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class JournalBank(Model):
    """A bank journal names the company bank account it pays from, and how its outgoing
    payments are made unless the vendor says otherwise."""

    __inherit__ = "Journal"

    bank_account = ManyToOne(
        "BankAccount",
        related_name="journals",
        on_delete="SET NULL",
        description="Bank Account",
        hint="The company account this bank journal pays from. Bank files and checks are drawn on it.",
        filter="Q(contact=None)",
    )
    outbound_payment_method = ManyToOne(
        "PaymentMethod",
        related_name="journals",
        on_delete="SET NULL",
        description="Default Payment Method",
        hint="How vendor payments from this journal are made when the vendor has no preference. "
        "Leave blank to pay outside the system.",
    )
