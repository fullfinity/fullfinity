# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_money


class PrintChecksWizard(Model):
    """Number the selected payments' checks from the first sheet loaded in the printer, record
    them in the check register, and print them."""

    _transient = True
    _verbose_name = "Print Checks"

    journal = ManyToOne("Journal", related_name="print_check_wizards", on_delete="CASCADE", description="Bank Journal")
    payment_ids = JSON(description="Payments")
    check_count = Integer(default=0, description="Checks")
    total_amount = Monetary(currency_field="currency", default=0.0, description="Total")
    currency = ManyToOne(
        "Currency", related_name="print_check_wizards", on_delete="SET NULL", description="Currency",
        default=lambda self: get_company_currency(self),
    )
    first_number = Integer(
        default=0,
        description="First Check Number",
        hint="The number pre-printed on the first sheet in the printer. The rest follow in order.",
    )

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        ids = (context or {}).get("active_ids") or []
        if not ids:
            return defaults
        payments = await get_model("Payment").filter(id__in=ids).prefetch_related("journal", "currency").all()
        if payments:
            journal = payments[0].journal
            defaults.update({
                "journal": journal,
                "payment_ids": [p.id for p in payments],
                "check_count": len(payments),
                "total_amount": round_money(sum(p.total_amount for p in payments), payments[0].currency),
                "currency": payments[0].currency,
                "first_number": journal.check_next_number,
            })
        return defaults

    async def action_print(self):
        Payment = get_model("Payment")
        IssuedCheck = get_model("IssuedCheck")
        payments = await Payment.filter(id__in=self.payment_ids or []).prefetch_related("contact").all()
        # Keep the order the payments were selected in: that is the order the sheets come out.
        order = {pid: i for i, pid in enumerate(self.payment_ids or [])}
        payments = sorted(payments, key=lambda p: order[p.id])
        if not payments:
            raise UserError(t("There are no payments to print."))
        for payment in payments:
            problem = await payment._check_print_problem()
            if problem:
                raise UserError(problem)
        if self.first_number <= 0:
            raise ValidationError(t("Enter the number printed on the first check."))
        numbers = [str(self.first_number + i) for i in range(len(payments))]
        used = await IssuedCheck.filter(journal=self.journal_id, number__in=numbers).values_list("number", flat=True).all()
        if used:
            raise UserError(t(
                "Check {numbers} was already used on this journal. Load the next unused check and enter its number.",
                numbers=summarize_list(sorted(used, key=int)),
            ))

        checks = await IssuedCheck.create([
            {
                "number": number, "journal": self.journal_id, "payment": p.id, "payee": p.contact_id,
                "amount": p.total_amount, "currency": p.currency_id, "issue_date": p.date,
            }
            for number, p in zip(numbers, payments)
        ])
        for payment, check in zip(payments, checks):
            await payment.update(issued_check=check.id, check_number=check.number)
        await self.fetch_related("journal")
        next_number = self.first_number + len(payments)
        if next_number > self.journal.check_next_number:
            # Advancing the stock counter is bookkeeping the printing itself implies; the
            # bookkeeper who prints does not (and should not) hold rights to edit journals.
            with elevate():
                await self.journal.update(check_next_number=next_number)

        report = await get_model("ReportAction").filter(identifier="check_print").first()
        return {
            "type": "report",
            "report_id": report.id,
            "model": "Payment",
            "instance_ids": [p.id for p in payments],
            "close": True,
            "reload": True,
        }
