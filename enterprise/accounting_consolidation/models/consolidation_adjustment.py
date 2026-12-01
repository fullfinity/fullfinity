# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConsolidationAdjustment(Model):
    """A top-side consolidation entry booked directly at the group level, in the
    presentation currency — for GAAP/IFRS reclassifications, fair-value uplifts,
    goodwill, or manual eliminations the auto-detector can't infer. Applied as a
    balanced debit/credit pair of ConsolidationLines when the run is computed."""

    _verbose_name = "Consolidation Adjustment"
    _name_field = "label"
    _order_by = ["sequence ASC"]

    run = ManyToOne("ConsolidationRun", related_name="adjustments", required=True, on_delete="CASCADE")
    label = Char(max_length=255, required=True, description="Description")
    debit_account = ManyToOne(
        "Account", related_name="consolidation_adj_debits", required=True, on_delete="RESTRICT",
        description="Debit Account",
        hint="The group account debited by this adjustment (increases an asset or expense, "
        "decreases a liability, equity or income).",
    )
    credit_account = ManyToOne(
        "Account", related_name="consolidation_adj_credits", required=True, on_delete="RESTRICT",
        description="Credit Account",
        hint="The group account credited by this adjustment — the other side of the entry "
        "(increases a liability, equity or income, decreases an asset or expense).",
    )
    amount = Monetary(default=0.0, description="Amount", currency_field="run__currency",
                   hint="In the group presentation currency. Debited to one account, credited to the other.")
    sequence = Integer(default=10, description="Sequence")
    note = Text(description="Note")

    @Model.validate("amount", "debit_account", "credit_account")
    async def _validate(self):
        for record in self:
            if not record.amount:
                raise ValidationError("A consolidation adjustment needs a non-zero amount.")
            if record.debit_account_id and record.credit_account_id and \
                    record.debit_account_id == record.credit_account_id:
                raise ValidationError("Debit and credit accounts must differ.")
