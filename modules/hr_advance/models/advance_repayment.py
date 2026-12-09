# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class AdvanceRepayment(Model):
    """The Record Repayment dialog: how much the employee handed back, on which day, and
    into which bank or cash journal. Its button books the incoming payment on the advance."""

    _transient = True
    _verbose_name = "Record Repayment"

    advance = ManyToOne(
        "EmployeeAdvance", related_name="repayment_dialogs", on_delete="CASCADE",
        description="Advance", readonly=True,
    )
    currency = ManyToOne(
        "Currency", related_name="advance_repayment_dialogs", on_delete="SET NULL",
        related_field="advance__currency", store=False, description="Currency",
    )
    amount = Monetary(currency_field="currency", description="Amount", hint="What the employee paid back.")
    date = Date(description="Date", default=lambda self: company_today())
    journal = ManyToOne(
        "Journal", related_name="advance_repayment_dialogs", on_delete="SET NULL",
        description="Paid Into",
        filter="Q(type__in=['Bank', 'Cash'])",
        hint="Leave blank to use the advances journal set in the Employees settings.",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        advance_id = (context or {}).get("advance_id")
        if advance_id:
            advance = await get_model("EmployeeAdvance").filter(id=advance_id).first()
            if advance:
                defaults["advance"] = advance
                # Repaying in full is the usual case; a part payment is one edit away.
                defaults["amount"] = await advance.balance()
        return defaults

    async def action_confirm(self):
        """Book the repayment and close the dialog."""
        if not self.advance_id:
            raise UserError(t("Open this from an advance."))
        advance = await get_model("EmployeeAdvance").filter(id=self.advance_id).first()
        journal = None
        if self.journal_id:
            journal = await get_model("Journal").filter(id=self.journal_id).first()
        when = self.date or await company_today(advance.company_id)
        await advance.receive_repayment(self.amount, when, journal=journal)
        return {"type": "close", "reload": True}
