# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise

from fullfinity.engine.base import *

from ._check_text import amount_in_figures, amount_in_words

CHECK_CODE = "check"


class PaymentCheck(Model):
    """A vendor payment made by check: the check it is printed as, and printing/voiding it."""

    __inherit__ = "Payment"

    # Printing and voiding happen on a POSTED payment (and voiding on a cancelled one).
    _controlled_edits = [{
        "id": "check_printing",
        "condition": "Q(state__in=['Posted', 'Cancelled'])",
        "exclusions": ["issued_check", "check_number"],
    }]

    issued_check = ManyToOne(
        "IssuedCheck", related_name="current_payments", on_delete="SET NULL",
        description="Check", clone=False,
    )
    check_number = Char(max_length=20, description="Check Number", clone=False)
    issued_check_state = Selection(
        choices=["Issued", "Voided"], related_field="issued_check__state", store=False,
        description="Check Status",
    )

    async def _is_check(self):
        if not self.payment_method_id:
            return False
        await self.fetch_related("payment_method")
        return self.payment_method.code == CHECK_CODE

    async def _dispatch_lock_reason(self):
        if self.issued_check_id:
            await self.fetch_related("issued_check")
            if self.issued_check.state == "Issued":
                return t(
                    "Payment {ref} has been printed as check {check} — void the check before changing how it is paid.",
                    ref=self.number or self.id, check=self.check_number,
                )
        return await super()._dispatch_lock_reason()

    async def cancel(self):
        # A cancelled payment's check must never be honoured: void it, so the next Positive
        # Pay file tells the bank.
        if self.issued_check_id:
            await self.fetch_related("issued_check")
            if self.issued_check.state == "Issued":
                # A trusted side effect of cancelling, like the ledger reversal: whoever may
                # cancel the payment may retire its check.
                with elevate():
                    await self.void_checks([self.issued_check])
        return await super().cancel()

    # ── Printing ────────────────────────────────────────────────────────────────────

    async def _check_print_problem(self):
        """Why this payment cannot be printed as a check now, or None."""
        ref = self.number or (self.contact.name if self.contact else self.id)
        if self.type != "Send" or self.state != "Posted":
            return t("{ref}: only posted outgoing payments are printed as checks.", ref=ref)
        if not await self._is_check():
            return t("{ref}: its payment method is not Check.", ref=ref)
        if self.issued_check_id:
            await self.fetch_related("issued_check")
            if self.issued_check.state == "Issued":
                return t("{ref}: already printed as check {check}.", ref=ref, check=self.check_number)
        return None

    async def action_print_checks(cls, records):
        """Print the selected payments on check stock."""
        problems = []
        for payment in records:
            await payment.fetch_related("contact")
            problem = await payment._check_print_problem()
            if problem:
                problems.append(problem)
        if problems:
            raise UserError(summarize_list(problems, limit=3, separator=" "))
        journals = {p.journal_id for p in records}
        if len(journals) != 1:
            raise UserError(t("Print checks from one bank journal at a time — each journal has its own check stock."))
        return {
            "type": "wizard",
            "model": "PrintChecksWizard",
            "title": t("Print Checks"),
            "ctx": {"active_ids": [p.id for p in records]},
        }

    async def action_void_check(cls, records):
        """Void the printed checks of these payments; they go back to the checks to print."""
        checks = []
        for payment in records:
            if payment.issued_check_id:
                await payment.fetch_related("issued_check")
                if payment.issued_check.state == "Issued":
                    checks.append(payment.issued_check)
        if not checks:
            raise UserError(t("None of these payments has a printed check to void."))
        await cls.void_checks(checks)
        return {
            "type": "notify",
            "color": "orange",
            "message": t_plural("Voided {count} check.", "Voided {count} checks.", count=len(checks)),
        }

    async def void_checks(cls, checks):
        """Void issued checks and detach them from their payments. The number stays used."""
        if not checks:
            return
        # Voided on the paying company's day, not the server's.
        journal = await get_model("Journal").filter(id=checks[0].journal_id).first()
        await get_model("IssuedCheck").update(
            checks, state="Voided", void_date=await company_today(journal.company_id),
        )
        payment_ids = [c.payment_id for c in checks]
        payments = await cls.filter(id__in=payment_ids, issued_check__in=[c.id for c in checks]).all()
        if payments:
            await cls.update(payments, issued_check=None, check_number=None)

    async def check_print_data(self):
        """What the check report prints, beyond the payment's own fields."""
        await self.fetch_related("journal", "contact", "contact__state", "contact__country", "company")
        journal = self.journal
        contact = self.contact
        address = []
        if journal.check_print_address and contact:
            address = [line for line in (contact.street, contact.street2) if line]
            city_line = " ".join(part for part in (
                f"{contact.city}," if contact.city and (contact.state or contact.zip) else contact.city,
                contact.state.code if contact.state and contact.state.code else (contact.state.name if contact.state else None),
                contact.zip,
            ) if part)
            if city_line:
                address.append(city_line)
        stub = await self.report_allocations()
        return {
            "words": amount_in_words(self.total_amount),
            "figures": amount_in_figures(self.total_amount),
            "layout": journal.check_layout,
            "offset_top": journal.check_offset_top,
            "offset_left": journal.check_offset_left,
            "payee": contact.name if contact else "",
            "address": address,
            "allocations": stub["allocations"],
            "unallocated": stub["unallocated_amount"],
        }
