from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float, is_zero
from datetime import date
import math


class ApplyCreditWizard(Model):
    """
    Transient wizard for applying a credit note/debit note OR unallocated payment to an invoice/bill.
    This creates reconciliation entries.
    """

    _transient = True
    _verbose_name = "Apply Credit"

    # Target document (invoice/bill to be paid)
    target_document = ManyToOne(
        "FinancialDocument",
        related_name="apply_credit_target_wizards",
        required=True,
        on_delete="CASCADE",
        description="Document to Pay",
    )

    # Credit document (credit note/debit note to apply) - optional
    credit_document = ManyToOne(
        "FinancialDocument",
        related_name="apply_credit_source_wizards",
        on_delete="CASCADE",
        description="Credit to Apply",
    )

    # Payment to apply - optional (for unallocated payments)
    payment = ManyToOne(
        "Payment",
        related_name="apply_credit_wizards",
        on_delete="CASCADE",
        description="Payment to Apply",
    )

    # Display fields (readonly info)
    target_number = Char(
        max_length=255,
        description="Invoice/Bill",
        readonly=True,
    )
    target_due = Monetary(
        description="Amount Due",
        readonly=True,
        currency_field="currency",
    )
    credit_number = Char(
        max_length=255,
        description="Credit Note",
        readonly=True,
    )
    credit_available = Monetary(
        description="Credit Available",
        readonly=True,
        currency_field="currency",
    )

    # Application fields
    amount = Monetary(
        description="Amount to Apply",
        required=True,
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="apply_credit_wizards",
        description="Currency",
        on_delete="SET NULL",
    )
    memo = Char(
        max_length=255,
        description="Memo",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """
        Populate defaults from the target document and credit source (document or payment).
        """
        defaults = await super()._default_get(context)

        if not context:
            return defaults

        env = env_ctx.get()

        target_id = context.get("default_target_document")
        credit_id = context.get("default_credit_document")
        payment_id = context.get("default_payment")

        if not target_id:
            return defaults

        # Must have either credit_document or payment
        if not credit_id and not payment_id:
            return defaults

        target = await get_model("FinancialDocument").filter(id=target_id).first()
        if not target:
            return defaults

        await target.fetch_related("currency", "contact", "company")

        # Set target document info
        defaults["target_document"] = target_id
        defaults["target_number"] = target.number or ""
        defaults["target_due"] = float(target.total_due or 0)

        # Set currency from target document (include full object for form display)
        if target.currency:
            defaults["currency"] = {
                "id": target.currency.id,
                "symbol": target.currency.symbol,
                "position": target.currency.position,
                "rounding": float(target.currency.rounding) if target.currency.rounding else 0.01,
            }

        # Helper to format amount with currency
        def format_amount(amount, currency):
            if currency:
                rounding = float(currency.rounding) if currency.rounding else 0.01
                precision = max(0, -int(round_float(math.log10(rounding), digits=0))) if rounding > 0 else 2
                formatted = f"{amount:,.{precision}f}"
                symbol = currency.symbol or ""
                if currency.position and currency.position.lower() == "before":
                    return f"{symbol}{formatted}"
                return f"{formatted} {symbol}"
            return f"{amount:,.2f}"

        if credit_id:
            # Applying a credit document (Credit Note / Debit Note)
            credit = await get_model("FinancialDocument").filter(id=credit_id).first()
            if credit:
                await credit.fetch_related("currency", "contact")
                defaults["credit_document"] = credit_id
                defaults["credit_number"] = credit.number or ""
                available = float(credit.total_due or 0)
                defaults["credit_available"] = format_amount(available, target.currency)

                # Default amount is the minimum of due and available
                max_apply = min(target.total_due or 0, available)
                defaults["amount"] = float(max_apply)

        elif payment_id:
            # Applying an unallocated payment
            payment = (
                await get_model("Payment")
                .filter(id=payment_id)
                .prefetch_related("entry", "entry__lines", "entry__lines__account")
                .first()
            )
            if payment:
                await payment.fetch_related("currency", "company")
                defaults["payment"] = payment_id
                defaults["credit_number"] = payment.number or ""

                # Calculate unallocated amount from JEL amount_residual
                unallocated_payment_currency = 0
                if payment.entry:
                    for line in payment.entry.lines or []:
                        if line.account and line.account.type in ("Receivable", "Payable"):
                            unallocated_payment_currency += abs(line.amount_residual or 0)

                # Convert unallocated to target document's currency if different
                payment_currency_id = payment.currency.id if payment.currency else None
                target_currency_id = target.currency.id if target.currency else None
                # Handle company as either Model object or int (FK)
                target_company = target.company
                payment_company = payment.company
                company_id = target_company.id if target_company else payment_company.id if payment_company else None

                if (
                    payment_currency_id
                    and target_currency_id
                    and payment_currency_id != target_currency_id
                    and company_id
                ):
                    CurrencyRate = get_model("CurrencyRate")
                    # Use payment date for conversion rate
                    unallocated_target_currency = await CurrencyRate.convert(
                        unallocated_payment_currency,
                        payment_currency_id,
                        target_currency_id,
                        company_id,
                        payment.date or date.today(),
                    )
                else:
                    unallocated_target_currency = unallocated_payment_currency

                defaults["credit_available"] = format_amount(unallocated_target_currency, target.currency)

                # Default amount is the minimum of due and unallocated (both now in target currency)
                max_apply = min(target.total_due or 0, unallocated_target_currency)
                defaults["amount"] = float(max_apply)

        return defaults

    @Model.validate("amount")
    async def validate_amount(self):
        """Validate the amount to apply."""
        if self.amount is not None and self.amount <= 0:
            raise UserError("Amount to apply must be greater than zero.")

    async def action_confirm(self):
        """
        Apply the credit/payment to the target document.
        Creates reconciliation entries.
        """
        if not self.target_document:
            raise UserError("Target document must be selected.")

        if not self.credit_document and not self.payment:
            raise UserError("Either a credit document or payment must be selected.")

        if not self.amount or self.amount <= 0:
            raise UserError("Amount must be greater than zero.")

        await self.fetch_related(
            "target_document",
            "target_document__contact",
            "target_document__company",
            "target_document__currency",
            "target_document__journal",
            "credit_document",
            "credit_document__contact",
            "credit_document__currency",
            "credit_document__journal",
            "payment",
            "payment__contact",
            "payment__currency",
            "payment__journal",
        )

        target = self.target_document
        await target.fetch_related("contact", "currency", "company", "journal")

        # Validate target is posted
        if target.state != "Posted":
            raise UserError("Target document must be posted.")

        env = env_ctx.get()
        Reconciliation = get_model("Reconciliation")

        if self.payment:
            # Applying an unallocated payment
            payment = self.payment
            await payment.fetch_related(
                "contact", "currency", "journal", "company", "entry", "entry__lines", "entry__lines__account"
            )

            if payment.state != "Posted":
                raise UserError("Payment must be posted.")

            # Validate same contact
            if target.contact.id != payment.contact.id:
                raise UserError("Payment and document must belong to the same contact.")

            # Validate amount doesn't exceed target document's due amount
            rounding = target.currency.rounding if target.currency else 0.01

            if self.amount > (target.total_due or 0) + rounding:
                raise UserError(f"Amount ({self.amount}) exceeds amount due on target document ({target.total_due}).")

            # Calculate unallocated from JEL amount_residual
            await payment.fetch_related("entry", "entry__lines", "entry__lines__account")
            unallocated_payment_currency = 0
            if payment.entry:
                for line in payment.entry.lines or []:
                    if line.account and line.account.type in ("Receivable", "Payable"):
                        unallocated_payment_currency += abs(line.amount_residual or 0)

            # Handle multi-currency: convert amounts for proper validation
            payment_currency_id = payment.currency.id if payment.currency else None
            target_currency_id = target.currency.id if target.currency else None
            # Handle company as either Model object or int (FK)
            target_company = target.company
            payment_company = payment.company
            company_id = target_company.id if target_company else payment_company.id if payment_company else None

            exchange_rate = 1.0
            if payment_currency_id and target_currency_id and payment_currency_id != target_currency_id and company_id:
                CurrencyRate = get_model("CurrencyRate")
                # Get rates using payment date
                payment_rate = await CurrencyRate.get_rate(
                    payment_currency_id, company_id, payment.date or date.today()
                )
                target_rate = await CurrencyRate.get_rate(target_currency_id, company_id, payment.date or date.today())

                if target_rate > 0:
                    # Exchange rate: how many units of target currency per 1 unit of payment currency
                    exchange_rate = payment_rate / target_rate

                # Convert unallocated to target currency for validation
                unallocated_target_currency = await CurrencyRate.convert(
                    unallocated_payment_currency,
                    payment_currency_id,
                    target_currency_id,
                    company_id,
                    payment.date or date.today(),
                )
            else:
                unallocated_target_currency = unallocated_payment_currency

            if self.amount > unallocated_target_currency + rounding:
                raise UserError(
                    f"Amount ({self.amount}) exceeds unallocated payment amount ({unallocated_target_currency:.2f} in document currency)."
                )

            # Create JEL-level reconciliation: match payment receivable lines with target receivable lines
            await target.fetch_related("entry", "entry__lines", "entry__lines__account")

            recv_types = ("Receivable", "Payable")
            target_recv_lines = [l for l in (target.entry.lines or []) if l.account and l.account.type in recv_types]
            payment_recv_lines = [l for l in (payment.entry.lines or []) if l.account and l.account.type in recv_types]

            remaining = self.amount
            for tgt_line in target_recv_lines:
                if remaining <= 0:
                    break
                tgt_residual = abs(tgt_line.amount_residual or 0)
                match_amount = min(remaining, tgt_residual)
                for pay_line in payment_recv_lines:
                    if match_amount <= 0:
                        break
                    pay_residual = abs(pay_line.amount_residual or 0)
                    if pay_residual <= 0:
                        continue
                    reconcile_amount = min(match_amount, pay_residual)
                    # Determine debit/credit by balance sign: positive = debit, negative = credit
                    tgt_balance = (tgt_line.debit or 0) - (tgt_line.credit or 0)
                    if tgt_balance >= 0:
                        d_line, c_line = tgt_line, pay_line
                    else:
                        d_line, c_line = pay_line, tgt_line
                    await Reconciliation.create(
                        debit_line=d_line.id,
                        credit_line=c_line.id,
                        amount=reconcile_amount,
                        currency=target.currency.id if target.currency else None,
                        exchange_rate=exchange_rate,
                        date=date.today(),
                    )
                    match_amount -= reconcile_amount
                    remaining -= reconcile_amount

            with elevate():
                await target.compute_totals()
                await target.compute_payment_status()
                await target.save()

        else:
            # Applying a credit document (Credit Note / Debit Note)
            credit = self.credit_document
            await credit.fetch_related("contact", "currency", "company", "journal")

            if credit.state != "Posted":
                raise UserError("Credit document must be posted.")

            # Validate same contact
            if target.contact.id != credit.contact.id:
                raise UserError("Both documents must belong to the same contact.")

            # Validate amount doesn't exceed limits
            rounding = target.currency.rounding if target.currency else 0.01

            if self.amount > (target.total_due or 0) + rounding:
                raise UserError(f"Amount ({self.amount}) exceeds amount due on target document ({target.total_due}).")

            if self.amount > (credit.total_due or 0) + rounding:
                raise UserError(f"Amount ({self.amount}) exceeds available credit ({credit.total_due}).")

            Payment = get_model("Payment")

            # Generate a reference for this credit application
            reference = f"Credit Application: {credit.number} → {target.number}"

            # Create payment record for the credit application
            payment = await Payment.create(
                number=f"CA/{credit.number}/{target.number}",
                date=date.today(),
                contact=target.contact.id,
                journal=target.journal.id,
                company=target.company.id,
                total_amount=self.amount,
                currency=self.currency.id if self.currency else None,
                exchange_rate=1.0,
                state="Posted",
                financial_document=target.id,
                memo=self.memo or reference,
            )

            # Create journal entry for the credit application (needs to exist before reconciliation)
            await self._create_credit_application_entry(payment, target, credit)

            # Create JEL-level reconciliations: match target and credit receivable lines
            await target.fetch_related("entry", "entry__lines", "entry__lines__account")
            await credit.fetch_related("entry", "entry__lines", "entry__lines__account")

            recv_types = ("Receivable", "Payable")
            target_recv_lines = [l for l in (target.entry.lines or []) if l.account and l.account.type in recv_types]
            credit_recv_lines = [l for l in (credit.entry.lines or []) if l.account and l.account.type in recv_types]

            # Match: target receivable (debit) ↔ credit receivable (credit)
            remaining = self.amount
            for tgt_line in target_recv_lines:
                if remaining <= 0:
                    break
                tgt_residual = abs(tgt_line.amount_residual or 0)
                match_amount = min(remaining, tgt_residual)
                for cr_line in credit_recv_lines:
                    if match_amount <= 0:
                        break
                    cr_residual = abs(cr_line.amount_residual or 0)
                    if cr_residual <= 0:
                        continue
                    reconcile_amount = min(match_amount, cr_residual)
                    # Determine debit/credit by balance sign: positive = debit, negative = credit
                    tgt_balance = (tgt_line.debit or 0) - (tgt_line.credit or 0)
                    if tgt_balance >= 0:
                        d_line, c_line = tgt_line, cr_line
                    else:
                        d_line, c_line = cr_line, tgt_line
                    await Reconciliation.create(
                        debit_line=d_line.id,
                        credit_line=c_line.id,
                        amount=reconcile_amount,
                        currency=self.currency.id if self.currency else None,
                        exchange_rate=1.0,
                        date=date.today(),
                    )
                    match_amount -= reconcile_amount
                    remaining -= reconcile_amount

            # Update both documents' totals and payment status
            with elevate():
                await target.compute_totals()
                await target.compute_payment_status()
                await target.save()
                await credit.compute_totals()
                await credit.compute_payment_status()
                await credit.save()

        return {"type": "close", "reload": True}

    async def _create_credit_application_entry(self, payment, target, credit):
        """
        Create journal entry for the credit application.
        This moves amounts between AR/AP accounts.
        """
        env = env_ctx.get()

        await target.journal.fetch_related("default_account")
        await credit.journal.fetch_related("default_account")
        await target.company.fetch_related("currency")

        target_account = target.journal.default_account
        credit_account = credit.journal.default_account

        company_currency = target.company.currency
        company_rounding = company_currency.rounding if company_currency else 0.01

        amount = round_float(self.amount, rounding=company_rounding)

        # Create journal entry
        entry = await get_model("JournalEntry").create(
            number=payment.number,
            date=date.today(),
            journal=target.journal.id,
            company=target.company.id,
            state="Draft",
            reference=self.memo or f"Credit application: {credit.number} to {target.number}",
            currency=self.currency.id if self.currency else None,
            company_currency=company_currency.id if company_currency else None,
        )

        lines = []

        if target.type in ["Customer Invoice", "Debit Note"]:
            # Applying credit note to customer invoice
            lines.append(
                {
                    "entry": entry.id,
                    "account": credit_account.id,
                    "debit": amount,
                    "credit": 0.0,
                    "label": f"Credit applied from {credit.number}",
                    "contact": target.contact.id,
                }
            )
            lines.append(
                {
                    "entry": entry.id,
                    "account": target_account.id,
                    "debit": 0.0,
                    "credit": amount,
                    "label": f"Credit applied to {target.number}",
                    "contact": target.contact.id,
                }
            )
        else:
            # Applying debit note to vendor bill
            lines.append(
                {
                    "entry": entry.id,
                    "account": target_account.id,
                    "debit": amount,
                    "credit": 0.0,
                    "label": f"Debit applied to {target.number}",
                    "contact": target.contact.id,
                }
            )
            lines.append(
                {
                    "entry": entry.id,
                    "account": credit_account.id,
                    "debit": 0.0,
                    "credit": amount,
                    "label": f"Debit applied from {credit.number}",
                    "contact": target.contact.id,
                }
            )

        await get_model("JournalEntryLine").create(lines)
        await entry.post()

        payment.entry = entry
        await payment.save()

        return entry
