# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import is_zero, round_float
from datetime import date


async def _rate_on(currency, company, on_date):
    """Rate of `currency` in `company`'s books on `on_date` (1 unit = N company currency).

    `required`: a payment recorded at a guessed parity rate is a wrong journal entry, and
    the wizard refusing to open with a message naming the currency and date is the
    actionable version of the same problem.
    """
    await company.fetch_related("currency")
    company_currency = company.currency
    if not company_currency or currency.id == company_currency.id:
        return 1.0
    return await get_model("CurrencyRate").get_rate(
        currency.id, company.id, on_date, required=True
    )


class RecordPaymentWizard(Model):
    """
    Transient wizard for recording a payment against a financial document.
    Supports partial payments with write-off and overpayments as customer credit.
    """

    _transient = True
    _verbose_name = "Record Payment"

    # Document reference (hidden)
    financial_document = ManyToOne(
        "FinancialDocument",
        related_name="record_payment_wizards",
        required=True,
        on_delete="CASCADE",
    )

    # Display fields (readonly info header)
    invoice_number = Char(
        max_length=255,
        description="Invoice",
        readonly=True,
    )
    contact_name = Char(
        max_length=255,
        description="Customer/Vendor",
        readonly=True,
    )
    invoice_total = Monetary(
        description="Invoice Total",
        readonly=True,
        currency_field="currency",
    )
    amount_due = Monetary(
        description="Amount Due",
        readonly=True,
        currency_field="currency",
    )

    # Payment fields
    amount = Monetary(
        description="Payment Amount",
        required=True,
        currency_field="currency",
    )
    date = Date(
        description="Payment Date",
        required=True,
        default=lambda self: company_today(),
    )
    journal = ManyToOne(
        "Journal",
        related_name="record_payment_wizards",
        description="Payment Method",
        required=True,
        on_delete="SET NULL",
        filter="Q(type__in=['Bank', 'Cash'])",
    )
    memo = Char(
        max_length=255,
        description="Memo",
    )
    currency = ManyToOne(
        "Currency",
        related_name="record_payment_wizards",
        description="Currency",
        on_delete="SET NULL",
    )
    exchange_rate = Float(
        description="Exchange Rate",
        default=1.0,
        precision=10,
    )

    # Write-off fields
    payment_difference = Monetary(
        description="Payment Difference",
        readonly=True,
        currency_field="currency",
        calculate="compute_payment_difference",
        store=False,
    )
    write_off_difference = Boolean(
        default=False,
        description="Write Off Difference",
    )
    write_off_account = ManyToOne(
        "Account",
        related_name="record_payment_write_offs",
        description="Write-off Account",
        on_delete="SET NULL",
    )
    write_off_label = Char(
        max_length=255,
        default="Write-off",
        description="Write-off Label",
    )

    @Model.calculate("amount", "amount_due")
    async def compute_payment_difference(self):
        """Compute the difference between amount due and payment amount."""
        for record in self:
            amount = record.amount
            due = record.amount_due
            record.payment_difference = due - amount

    @Model.ui_effect("amount")
    async def on_amount_change(self):
        """Reset write-off when amount changes."""
        amount = self.amount
        due = self.amount_due
        diff = due - amount
        self.payment_difference = diff
        # Auto-uncheck write-off if paying full amount or overpaying
        if diff <= 0:
            self.write_off_difference = False

    @Model.ui_effect("date", "currency")
    async def update_exchange_rate(self):
        """Re-resolve the rate when the payment date or currency changes.

        `_default_get` only ever sees the date the wizard OPENS with. Back-dating the
        payment in the form is the whole reason the rate would differ from the document's,
        so without this the one case that realizes an exchange difference is the one case
        that never recomputes -- and the field is readonly, so there was no manual way
        around it either. Mirrors `Payment.update_exchange_rate` for the standalone form.
        """
        if not self.currency or not self.date:
            return
        await self.fetch_related("currency", "financial_document", "financial_document__company")
        company = self.financial_document.company if self.financial_document else None
        if not company:
            return
        self.exchange_rate = await _rate_on(self.currency, company, self.date)

    async def _default_get(cls, context: dict = None) -> dict:
        """
        Populate defaults from the active financial document.
        """
        defaults = await super()._default_get(context)

        if not context:
            return defaults

        record_id = context.get("active_id") or context.get("default_financial_document")
        if not record_id:
            return defaults

        env = env_ctx.get()
        record = await get_model("FinancialDocument").filter(id=record_id).first()
        if not record:
            return defaults

        await record.fetch_related("contact", "currency", "company")

        # Set document reference
        defaults["financial_document"] = record_id

        # Set display fields
        defaults["invoice_number"] = record.number or ""
        if record.contact:
            defaults["contact_name"] = record.contact.display_name
        defaults["invoice_total"] = record.total_amount
        defaults["amount_due"] = record.total_due

        # Set default amount to total due
        defaults["amount"] = record.total_due
        defaults["payment_difference"] = 0

        if record.currency:
            defaults["currency"] = record.currency

        # The document's company's Bank/Cash journal — the same answer the Payment form
        # gives (`Journal.resolve_default`: ordered, shared-journal fallback), as a record.
        if record.company:
            await get_model("Journal").apply_defaults(
                defaults, {"journal": ["Bank", "Cash"]}, company_id=record.company.id
            )

        # Set exchange rate at the PAYMENT's date -- not today's. The two coincide for a
        # payment recorded on the day it was received, which is exactly why reading today's
        # rate went unnoticed: a back-dated payment was valued at today's rate, so the
        # difference against the document's own rate came out as zero and the exchange
        # gain/loss it should have realized was never recorded at all.
        if record.currency and record.company:
            defaults["exchange_rate"] = await _rate_on(
                record.currency, record.company, defaults.get("date") or await company_today(record.company_id)
            )

        return defaults

    async def action_confirm(self):
        """
        Create the payment and reconciliation records.
        Handles partial payments with write-off and overpayments as credit.
        """
        if not self.financial_document:
            raise UserError("No document selected.")

        if not self.amount or self.amount <= 0:
            raise UserError("Payment amount must be greater than zero.")

        await self.fetch_related("financial_document", "journal", "currency")
        record = self.financial_document
        await record.fetch_related("contact", "company", "journal", "currency")

        if record.state != "Posted":
            raise UserError("Can only record payments for posted documents.")

        env = env_ctx.get()
        rounding = record.currency.rounding if record.currency else 0.01

        # Calculate payment difference
        payment_diff = (record.total_due) - self.amount

        # Validate write-off
        if payment_diff > rounding and not self.write_off_difference:
            # Partial payment without write-off - this is allowed, leave balance open
            pass
        elif payment_diff > rounding and self.write_off_difference:
            # Write-off requested. Use the chosen account, else resolve the write_off role
            # so the user isn't forced to hand-pick one (resolve_role raises a clear
            # "Map Key Accounts" error only if the chart has nowhere to book it).
            if not self.write_off_account:
                self.write_off_account = await get_model("Account").resolve_role("write_off")

        # Determine payment direction
        is_inbound = record.type in ["Customer Invoice", "Debit Note"]

        # Create payment. Its direction AND its partner come from the document: a refund
        # paid out on a customer's credit note is a Send with a Customer — it settles on
        # Receivable, where the credit note sits.
        payment_type, partner_type = record.settling_payment_side()
        payment = await get_model("Payment").create(
            type=payment_type,
            partner_type=partner_type,
            date=self.date,
            contact=record.contact.id,
            journal=self.journal.id,
            company=record.company.id,
            total_amount=self.amount,
            currency=self.currency.id if self.currency else None,
            exchange_rate=self.exchange_rate or 1.0,
            state="Posted",
            financial_document=record.id,
            memo=self.memo,
        )

        # The payment is created already posted, so it never runs `post()` — take its
        # number here, the same way posting would. Numbering derives from the journal's
        # existing payments, so it must not be minted separately: a second source of
        # numbers drifts from the documents and eventually re-issues one that exists.
        await payment.assign_number("number")

        # The GL entry and JEL-level reconciliation are system-maintained ledger
        # postings (JournalEntry/Line/Reconciliation are invoicing_admin-only). A
        # billing user (invoicing_user) is authorized to record the payment but must
        # not hold direct GL rights, so post the ledger side as a system op.
        with elevate():
            # Create journal entry first (so JEL lines exist for reconciliation)
            entry = await self._create_payment_entry(payment, record, is_inbound, payment_diff)
            if entry:
                payment.entry = entry
                await payment.save()

            # Create JEL-level reconciliation: match invoice receivable lines with payment receivable lines
            await record.fetch_related("entry", "entry__lines", "entry__lines__account")
            await payment.fetch_related("entry", "entry__lines", "entry__lines__account")

            recv_types = ("Receivable", "Payable")
            invoice_recv_lines = sorted(
                [l for l in (record.entry.lines or []) if l.account and l.account.type in recv_types],
                key=lambda l: l.due_date or date.max,
            )
            payment_recv_lines = [l for l in (payment.entry.lines or []) if l.account and l.account.type in recv_types]

            # What is open on each side, in company currency — the invoice's lines LOCKED, so
            # a payment recorded at the same moment by someone else waits and then sees what
            # this one settled. It used to read "residual, else the full amount": a fully
            # paid line's residual is 0, which read as "not computed yet" and was matched in
            # full again — a second payment flipped a Paid invoice to Unpaid with its whole
            # total due. What a payment cannot settle stays open on it, as the customer's
            # credit, exactly as an overpayment does.
            Reconciliation = get_model("Reconciliation")
            open_amounts = await get_model("JournalEntryLine").open_amounts(
                [l.id for l in invoice_recv_lines + payment_recv_lines], lock=True)
            remaining = sum(open_amounts.get(l.id, 0.0) for l in payment_recv_lines)
            settlement_recons = []
            for inv_line in invoice_recv_lines:
                if remaining <= 0:
                    break
                match_amount = min(remaining, open_amounts.get(inv_line.id, 0.0))
                for pay_line in payment_recv_lines:
                    if match_amount <= 0:
                        break
                    pay_residual = open_amounts.get(pay_line.id, 0.0)
                    if pay_residual <= 0:
                        continue
                    reconcile_amount = min(match_amount, pay_residual)
                    open_amounts[pay_line.id] = pay_residual - reconcile_amount
                    # Determine debit/credit by balance sign: positive = debit, negative = credit
                    inv_balance = inv_line.debit - inv_line.credit
                    if inv_balance >= 0:
                        d_line, c_line = inv_line, pay_line
                    else:
                        d_line, c_line = pay_line, inv_line
                    settlement_recons += await Reconciliation.create(
                        debit_line=d_line.id,
                        credit_line=c_line.id,
                        amount=reconcile_amount,
                        currency=self.currency.id if self.currency else None,
                        exchange_rate=self.exchange_rate or 1.0,
                        date=self.date,
                    )
                    match_amount -= reconcile_amount
                    remaining -= reconcile_amount

            # Settled in its own currency, the document may still hold a few fils/cents in
            # the company's: each part was converted and rounded on its own. That is a
            # realised exchange difference — booked, so the receivable closes too.
            # What each match settled in the invoice's own currency, adding up to the payment.
            await Reconciliation.share_out_foreign(settlement_recons, record)
            if settlement_recons:
                await Reconciliation.close_exchange_residue(record, settlement_recons, self.date)

        # The reconcile above is enough: `compute_totals` declares `entry__lines__amount_residual`
        # and `compute_payment_status` declares `total_due`, so the cascade recomputes and
        # persists both on its own. Recomputing by hand here dates from a time when that
        # chain stopped one model short; it does not any more.

        return {"type": "close", "reload": True}

    async def _write_off_company_amount(self, record, payment_diff, record_rate, payment_leg, rounding):
        """What the write-off takes off the receivable/payable, in company currency.

        A write-off clears the rest of the document, so its leg is what the document's
        control lines still carry beyond the payment's own leg — not the written-off amount
        converted and rounded on its own. Each conversion rounds separately, and the two legs
        then missed the booked total by a cent: an 841.68 EUR invoice paid 824.85 with 16.83
        written off was left Partially Paid with 0.01 due. In the document's own currency
        (rate 1) the two answers are the same."""
        converted = round_float(payment_diff * record_rate, rounding=rounding)
        await record.fetch_related("entry", "entry__lines", "entry__lines__account")
        control = [
            line.id for line in (record.entry.lines or [])
            if line.account and line.account.type in ("Receivable", "Payable")
        ] if record.entry else []
        if not control:
            return converted
        still_open = sum((await get_model("JournalEntryLine").open_amounts(control)).values())
        remainder = round_float(still_open - payment_leg, rounding=rounding)
        # Only a rounding difference is absorbed; anything larger is not this write-off's.
        if remainder > 0 and abs(remainder - converted) <= rounding * 2 + 1e-9:
            return remainder
        return converted

    async def _create_payment_entry(self, payment, record, is_inbound, payment_diff):
        """
        Create the journal entry for the payment.
        Handles write-offs and exchange rate differences.
        """
        env = env_ctx.get()

        await self.journal.fetch_related("default_account")
        bank_account = self.journal.default_account

        if not bank_account:
            raise UserError("Payment method must have a default account configured.")

        await record.journal.fetch_related("default_account")
        ar_ap_account = record.journal.default_account

        if not ar_ap_account:
            raise UserError("Document journal must have a default account configured.")

        # Cash side lands in the in-transit Outstanding account first when the
        # company uses the outstanding-funds (bank reconciliation) flow; otherwise
        # it goes straight to Bank. The AR/AP leg (which reconciles the invoice) is
        # unchanged either way.
        use_outstanding = bool(await get_app_config("use_outstanding_accounts", record.company.id))
        if use_outstanding:
            cash_account = await self.journal.resolve_outstanding_account("Receive" if is_inbound else "Send")
        else:
            cash_account = bank_account

        await record.company.fetch_related("currency")
        company_currency = record.company.currency
        company_rounding = company_currency.rounding if company_currency else 0.01

        # Calculate amounts
        payment_amount = self.amount
        payment_rate = self.exchange_rate or 1.0
        record_rate = record.exchange_rate or 1.0

        payment_company_amount = round_float(payment_amount * payment_rate, rounding=company_rounding)
        record_company_amount = round_float(payment_amount * record_rate, rounding=company_rounding)
        # Signed company-currency difference between the two valuations of the same foreign
        # amount. This entry carries both rates on its own legs -- cash at the payment's,
        # receivable/payable at the document's -- so it is already out of balance by exactly
        # this much and needs only the P&L leg to close.
        Reconciliation = get_model("Reconciliation")
        exchange_diff = await Reconciliation.realized_difference(
            payment_amount, payment_rate, record_rate, company_rounding
        )
        # A payment that CLOSES the document clears what its control lines still carry —
        # the leftover of rounding each part on its own is this payment's exchange
        # difference (Reconciliation.clearance, shared by every settlement path).
        record_company_amount = await Reconciliation.clearance(
            record, payment_amount, record_rate, company_rounding,
            may_close=not self.write_off_difference,
        )
        exchange_diff = round_float(payment_company_amount - record_company_amount, rounding=company_rounding)

        # Create journal entry (company/company_currency derived from journal via related_field)
        entry = await get_model("JournalEntry").create(
            # NO number — the entry takes its own from its journal's series when it posts.
            # The payment is named on the reference and linked by `entry`.
            date=self.date,
            journal=self.journal.id,
            state="Draft",
            reference=self.memo or f"Payment for {record.number}",
            currency=self.currency.id if self.currency else None,
        )

        lines = []
        payment_currency_id = self.currency.id if self.currency else None
        # A write-off is measured against what the DOCUMENT still owes, so its legs carry
        # the document's currency and the foreign amount they clear. Without them the
        # receivable kept the written-off foreign amount open — a settled invoice that
        # every revaluation then marked to market as if it were still owed.
        document_currency_id = record.currency.id if record.currency else None

        if is_inbound:
            # Receiving payment
            lines.append(
                {
                    "entry": entry.id,
                    "account": cash_account.id,
                    "debit": payment_company_amount,
                    "credit": 0.0,
                    "label": f"Payment received - {record.number}",
                    "contact": record.contact.id,
                    "currency": payment_currency_id,
                    "amount_currency": payment_amount,
                }
            )
            lines.append(
                {
                    "entry": entry.id,
                    "account": ar_ap_account.id,
                    "debit": 0.0,
                    "credit": record_company_amount,
                    "label": f"Payment received - {record.number}",
                    "contact": record.contact.id,
                    "currency": payment_currency_id,
                    "amount_currency": -payment_amount,
                }
            )

            # Exchange gain/loss — the currency_exchange_* roles (Setup → Key Accounts).
            # The direction decides which way the sign reads: receiving more company
            # currency than the receivable carried is a gain, paying out more than the
            # payable carried is a loss.
            if abs(exchange_diff) > company_rounding / 2:  # a whole cent is a difference
                lines.append(
                    await Reconciliation.exchange_gain_loss_line(
                        entry.id,
                        exchange_diff,
                        is_inbound,
                        record.company.id,
                        record.contact.id,
                        record.number,
                    )
                )

            # Write-off (if enabled and there's a difference)
            if self.write_off_difference and payment_diff > 0:
                await self.fetch_related("write_off_account")
                write_off_company_amount = await self._write_off_company_amount(
                    record, payment_diff, record_rate, record_company_amount, company_rounding
                )
                lines.append(
                    {
                        "entry": entry.id,
                        "account": self.write_off_account.id,
                        "debit": write_off_company_amount,
                        "credit": 0.0,
                        "label": self.write_off_label or "Write-off",
                        "contact": record.contact.id,
                        "currency": document_currency_id,
                        "amount_currency": payment_diff,
                    }
                )
                # Additional credit to AR for write-off
                lines.append(
                    {
                        "entry": entry.id,
                        "account": ar_ap_account.id,
                        "debit": 0.0,
                        "credit": write_off_company_amount,
                        "label": self.write_off_label or "Write-off",
                        "contact": record.contact.id,
                        "currency": document_currency_id,
                        "amount_currency": -payment_diff,
                    }
                )

        else:
            # Making payment (vendor bill)
            lines.append(
                {
                    "entry": entry.id,
                    "account": ar_ap_account.id,
                    "debit": record_company_amount,
                    "credit": 0.0,
                    "label": f"Payment made - {record.number}",
                    "contact": record.contact.id,
                    "currency": payment_currency_id,
                    "amount_currency": payment_amount,
                }
            )
            lines.append(
                {
                    "entry": entry.id,
                    "account": cash_account.id,
                    "debit": 0.0,
                    "credit": payment_company_amount,
                    "label": f"Payment made - {record.number}",
                    "contact": record.contact.id,
                    "currency": payment_currency_id,
                    "amount_currency": -payment_amount,
                }
            )

            # Exchange gain/loss — the currency_exchange_* roles (Setup → Key Accounts).
            # The direction decides which way the sign reads: receiving more company
            # currency than the receivable carried is a gain, paying out more than the
            # payable carried is a loss.
            if abs(exchange_diff) > company_rounding / 2:  # a whole cent is a difference
                lines.append(
                    await Reconciliation.exchange_gain_loss_line(
                        entry.id,
                        exchange_diff,
                        is_inbound,
                        record.company.id,
                        record.contact.id,
                        record.number,
                    )
                )

            # Write-off for vendor bills
            if self.write_off_difference and payment_diff > 0:
                await self.fetch_related("write_off_account")
                write_off_company_amount = await self._write_off_company_amount(
                    record, payment_diff, record_rate, record_company_amount, company_rounding
                )
                lines.append(
                    {
                        "entry": entry.id,
                        "account": ar_ap_account.id,
                        "debit": write_off_company_amount,
                        "credit": 0.0,
                        "label": self.write_off_label or "Write-off",
                        "contact": record.contact.id,
                        "currency": document_currency_id,
                        "amount_currency": payment_diff,
                    }
                )
                lines.append(
                    {
                        "entry": entry.id,
                        "account": self.write_off_account.id,
                        "debit": 0.0,
                        "credit": write_off_company_amount,
                        "label": self.write_off_label or "Write-off",
                        "contact": record.contact.id,
                        "currency": document_currency_id,
                        "amount_currency": -payment_diff,
                    }
                )

        await get_model("JournalEntryLine").create(lines)
        await entry.post()

        return entry
