# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.modules.invoicing.models._ach import ach_return_choices


class PaymentNacha(Model):
    """An ACH payment's trace number (how the bank and the payee's bank refer to it) and,
    when the payee's bank sends it back, the return."""

    __inherit__ = "Payment"

    # Written by generating the file (trace) and by recording a return — both on a payment
    # that is already posted or, after a return, cancelled.
    _controlled_edits = [{
        "id": "ach_return_record",
        "condition": "Q(state__in=['Posted', 'Cancelled'])",
        "exclusions": ["ach_trace_number", "ach_return", "ach_return_date"],
    }]

    ach_trace_number = Char(max_length=15, description="ACH Trace Number", clone=False)
    ach_return = Selection(
        choices=ach_return_choices(),
        description="ACH Return",
        clone=False,
        hint="Why the payee's bank sent the payment back.",
    )
    ach_return_date = Date(description="Returned On", clone=False)

    async def action_record_ach_return(self):
        """Record that the payee's bank returned this ACH payment."""
        return {
            "type": "wizard",
            "model": "AchReturnWizard",
            "title": t("Record ACH Return"),
            "ctx": {"default_payment": self.id},
        }
