# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class IssuedCheck(Model):
    """One check number used on a sheet of check stock — the check register.

    A number is used once, whatever happens to the paper: a check that jammed, was spoiled or
    was cancelled stays here as Voided, and the reprint takes a new number. That is what the
    bank's Positive Pay compares against, and what an auditor reconciles the stock to.
    """

    _verbose_name = "Issued Check"
    _order_by = ["journal ASC", "number DESC"]
    _unique_together = [("journal", "number")]
    _track = True
    _name_field = "number"

    # What was printed never changes. Voiding it, and reporting it to the bank, are the only
    # writes a check takes after it is issued.
    _controlled_edits = [{
        "exclusions": ["state", "void_date", "issue_reported", "void_reported"],
        "condition": "Q(state__in=['Issued', 'Voided'])",
    }]

    number = Char(max_length=20, required=True, description="Check Number")
    state = Selection(choices=["Issued", "Voided"], default="Issued", description="Status")
    journal = ManyToOne(
        "Journal", related_name="issued_checks", on_delete="RESTRICT", required=True, description="Bank Journal",
    )
    company = ManyToOne(
        "Company", related_name="issued_checks", on_delete="CASCADE", required=True,
        related_field="journal__company", description="Company",
    )
    payment = ManyToOne(
        "Payment", related_name="issued_checks", on_delete="RESTRICT", required=True, description="Payment",
    )
    payee = ManyToOne("Contact", related_name="issued_checks", on_delete="RESTRICT", description="Payee", searchable=True)
    amount = Monetary(currency_field="currency", required=True, description="Amount")
    currency = ManyToOne(
        "Currency", related_name="issued_checks", on_delete="RESTRICT", required=True, description="Currency",
    )
    issue_date = Date(required=True, description="Check Date")
    void_date = Date(description="Voided On")
    issue_reported = ManyToOne(
        "PositivePayFile", related_name="issues", on_delete="SET NULL",
        description="Issue Sent In", hint="The Positive Pay file that told the bank this check was issued.",
    )
    void_reported = ManyToOne(
        "PositivePayFile", related_name="voids", on_delete="SET NULL",
        description="Void Sent In", hint="The Positive Pay file that told the bank this check is void.",
    )

    async def action_void(cls, records):
        """Void these checks. Their payments go back to the checks waiting to be printed."""
        await get_model("Payment").void_checks([r for r in records if r.state == "Issued"])
