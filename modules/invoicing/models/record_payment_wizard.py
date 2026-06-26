from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float, is_zero
from datetime import date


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
        default=lambda self: date.today(),
    )
    journal = ManyToOne(
        "Journal",
        related_name="record_payment_wizards",
        description="Payment Method",
        required=True,
        on_delete="SET NULL",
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
            amount = record.amount or 0
            due = record.amount_due or 0
            record.payment_difference = due - amount

    @Model.ui_effect("amount")
    async def on_amount_change(self):
        """Reset write-off when amount changes."""
        amount = self.amount or 0
        due = self.amount_due or 0
        diff = due - amount
        self.payment_difference = diff
        # Auto-uncheck write-off if paying full amount or overpaying
        if diff <= 0:
            self.write_off_difference = False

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
        defaults["invoice_total"] = record.total_amount or 0
        defaults["amount_due"] = record.total_due or 0

        # Set default amount to total due
        defaults["amount"] = record.total_due or 0
        defaults["payment_difference"] = 0

        if record.currency:
            defaults["currency"] = record.currency

        # Get default payment journal (Bank or Cash)
        Journal = get_model("Journal")
        company_id = record.company.id if record.company else None
        payment_journal = await Journal.filter(type__in=["Bank", "Cash"], company=company_id).first()
        if payment_journal:
            defaults["journal"] = payment_journal.id

        # Set exchange rate
        if record.currency and record.company:
            await record.company.fetch_related("currency")
            company_currency = record.company.currency
            if company_currency and record.currency.id != company_currency.id:
                CurrencyRate = get_model("CurrencyRate")
                defaults["exchange_rate"] = await CurrencyRate.get_rate(
                    record.currency.id, record.company.id, date.today()
                )
            else:
                defaults["exchange_rate"] = 1.0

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
        payment_diff = (record.total_due or 0) - self.amount

        # Validate write-off
        if payment_diff > rounding and not self.write_off_difference:
            # Partial payment without write-off - this is allowed, leave balance open
            pass
        elif payment_diff > rounding and self.write_off_difference:
            # Write-off requested - need write-off account
            if not self.write_off_account:
                raise UserError("Please select a write-off account.")

        # Generate payment number
        await self.journal.fetch_related("numbering_sequence")
        with elevate():
            payment_number = await self.journal.numbering_sequence.generate_sequence(date=self.date)

        # Determine payment direction
        is_inbound = record.type in ["Customer Invoice", "Debit Note"]

        # Create payment
        payment = await get_model("Payment").create(
            number=payment_number,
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

        # Compute remaining in company currency from actual payment AR/AP lines.
        # This covers both the payment amount and write-off AR/AP lines automatically,
        # and avoids currency mismatch (amount_residual is always in company currency).
        Reconciliation = get_model("Reconciliation")
        remaining = sum(
            abs(l.amount_residual) if l.amount_residual else abs((l.debit or 0) - (l.credit or 0))
            for l in payment_recv_lines
        )
        for inv_line in invoice_recv_lines:
            if remaining <= 0:
                break
            inv_residual = (
                abs(inv_line.amount_residual)
                if inv_line.amount_residual
                else abs((inv_line.debit or 0) - (inv_line.credit or 0))
            )
            match_amount = min(remaining, inv_residual)
            for pay_line in payment_recv_lines:
                if match_amount <= 0:
                    break
                pay_residual = (
                    abs(pay_line.amount_residual)
                    if pay_line.amount_residual
                    else abs((pay_line.debit or 0) - (pay_line.credit or 0))
                )
                if pay_residual <= 0:
                    continue
                reconcile_amount = min(match_amount, pay_residual)
                # Determine debit/credit by balance sign: positive = debit, negative = credit
                inv_balance = (inv_line.debit or 0) - (inv_line.credit or 0)
                if inv_balance >= 0:
                    d_line, c_line = inv_line, pay_line
                else:
                    d_line, c_line = pay_line, inv_line
                await Reconciliation.create(
                    debit_line=d_line.id,
                    credit_line=c_line.id,
                    amount=reconcile_amount,
                    currency=self.currency.id if self.currency else None,
                    exchange_rate=self.exchange_rate or 1.0,
                    date=self.date,
                )
                match_amount -= reconcile_amount
                remaining -= reconcile_amount

        # Recompute document totals and payment status
        with elevate():
            await record.compute_totals()
            await record.compute_payment_status()
            await record.save()

        return {"type": "close", "reload": True}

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

        await record.company.fetch_related("currency")
        company_currency = record.company.currency
        company_rounding = company_currency.rounding if company_currency else 0.01

        # Calculate amounts
        payment_amount = self.amount
        payment_rate = self.exchange_rate or 1.0
        record_rate = record.exchange_rate or 1.0

        payment_company_amount = round_float(payment_amount * payment_rate, rounding=company_rounding)
        record_company_amount = round_float(payment_amount * record_rate, rounding=company_rounding)
        exchange_diff = payment_company_amount - record_company_amount

        # Create journal entry (company/company_currency derived from journal via related_field)
        entry = await get_model("JournalEntry").create(
            number=payment.number,
            date=self.date,
            journal=self.journal.id,
            state="Draft",
            reference=self.memo or f"Payment for {record.number}",
            currency=self.currency.id if self.currency else None,
        )

        lines = []
        payment_currency_id = self.currency.id if self.currency else None

        if is_inbound:
            # Receiving payment
            lines.append(
                {
                    "entry": entry.id,
                    "account": bank_account.id,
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

            # Exchange gain/loss (get from company config)
            if abs(exchange_diff) > company_rounding:
                Account = get_model("Account")

                if exchange_diff > 0:
                    gain_account_id = await get_app_config("exchange_gain_account", record.company.id)
                    gain_account = await Account.filter(id=gain_account_id).first() if gain_account_id else None
                    if not gain_account:
                        gain_account = await Account.filter(identifier="currency_exchange_gain").first()
                    if gain_account:
                        lines.append(
                            {
                                "entry": entry.id,
                                "account": gain_account.id,
                                "debit": 0.0,
                                "credit": exchange_diff,
                                "label": f"Exchange gain - {record.number}",
                                "contact": record.contact.id,
                            }
                        )
                else:
                    loss_account_id = await get_app_config("exchange_loss_account", record.company.id)
                    loss_account = await Account.filter(id=loss_account_id).first() if loss_account_id else None
                    if not loss_account:
                        loss_account = await Account.filter(identifier="currency_exchange_loss").first()
                    if loss_account:
                        lines.append(
                            {
                                "entry": entry.id,
                                "account": loss_account.id,
                                "debit": abs(exchange_diff),
                                "credit": 0.0,
                                "label": f"Exchange loss - {record.number}",
                                "contact": record.contact.id,
                            }
                        )

            # Write-off (if enabled and there's a difference)
            if self.write_off_difference and payment_diff > 0:
                await self.fetch_related("write_off_account")
                write_off_company_amount = round_float(payment_diff * record_rate, rounding=company_rounding)
                lines.append(
                    {
                        "entry": entry.id,
                        "account": self.write_off_account.id,
                        "debit": write_off_company_amount,
                        "credit": 0.0,
                        "label": self.write_off_label or "Write-off",
                        "contact": record.contact.id,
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
                    "account": bank_account.id,
                    "debit": 0.0,
                    "credit": payment_company_amount,
                    "label": f"Payment made - {record.number}",
                    "contact": record.contact.id,
                    "currency": payment_currency_id,
                    "amount_currency": -payment_amount,
                }
            )

            # Exchange gain/loss for outbound (get from company config)
            if abs(exchange_diff) > company_rounding:
                Account = get_model("Account")

                if exchange_diff < 0:
                    gain_account_id = await get_app_config("exchange_gain_account", record.company.id)
                    gain_account = await Account.filter(id=gain_account_id).first() if gain_account_id else None
                    if not gain_account:
                        gain_account = await Account.filter(identifier="currency_exchange_gain").first()
                    if gain_account:
                        lines.append(
                            {
                                "entry": entry.id,
                                "account": gain_account.id,
                                "debit": 0.0,
                                "credit": abs(exchange_diff),
                                "label": f"Exchange gain - {record.number}",
                                "contact": record.contact.id,
                            }
                        )
                else:
                    loss_account_id = await get_app_config("exchange_loss_account", record.company.id)
                    loss_account = await Account.filter(id=loss_account_id).first() if loss_account_id else None
                    if not loss_account:
                        loss_account = await Account.filter(identifier="currency_exchange_loss").first()
                    if loss_account:
                        lines.append(
                            {
                                "entry": entry.id,
                                "account": loss_account.id,
                                "debit": exchange_diff,
                                "credit": 0.0,
                                "label": f"Exchange loss - {record.number}",
                                "contact": record.contact.id,
                            }
                        )

            # Write-off for vendor bills
            if self.write_off_difference and payment_diff > 0:
                await self.fetch_related("write_off_account")
                write_off_company_amount = round_float(payment_diff * record_rate, rounding=company_rounding)
                lines.append(
                    {
                        "entry": entry.id,
                        "account": ar_ap_account.id,
                        "debit": write_off_company_amount,
                        "credit": 0.0,
                        "label": self.write_off_label or "Write-off",
                        "contact": record.contact.id,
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
                    }
                )

        await get_model("JournalEntryLine").create(lines)
        await entry.post()

        return entry
