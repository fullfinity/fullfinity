from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float
from fullfinity.engine.core.models.action_builder import get_action


class Payment(Model):
    _verbose_name = "Payment"
    _track = True
    _controlled_edits = {"exclusions": ["state", "entry"], "condition": "Q(state__in=['Posted', 'Cancelled'])"}

    number = Char(
        max_length=50,
        description="Payment Reference",
        default="New",
        clone=False,
    )
    type = Selection(
        choices=["Receive", "Send"],
        description="Payment Type",
        required=True,
        default="Receive",
        max_length=20,
        hint="Receive = Customer Payment (incoming), Send = Vendor Payment (outgoing)",
    )
    date = Date(
        description="Payment Date",
        required=True,
    )
    contact = ManyToOne(
        "Contact",
        related_name="payments",
        required=True,
        description="Contact",
        on_delete="RESTRICT",
    )
    journal = ManyToOne(
        "Journal",
        related_name="payments",
        required=True,
        description="Journal",
        on_delete="RESTRICT",
    )
    company = ManyToOne(
        "Company",
        related_name="payments",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )
    total_amount = Monetary(
        description="Total Payment Amount",
        required=True,
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="payments",
        description="Currency",
        on_delete="SET NULL",
    )
    exchange_rate = Float(
        description="Exchange Rate",
        default=1.0,
        precision=10,
        hint="Rate at payment date: 1 unit of payment currency = X units of company currency",
    )
    entry = ManyToOne(
        "JournalEntry",
        related_name="payments",
        description="Journal Entry",
        on_delete="SET NULL",
        clone=False,
    )
    state = Selection(
        choices=["Draft", "Posted", "Cancelled"],
        description="Payment State",
        default="Draft",
        max_length=20,
        clone=False,
    )
    memo = Char(
        max_length=255,
        description="Memo",
    )
    invoices_count = Integer(
        description="Invoices Count",
        calculate="get_invoices_count",
        store=False,
    )

    @Model.calculate("entry", "entry__lines", "entry__lines__amount_residual")
    async def get_invoices_count(self):
        """Count reconciled documents by tracing through JEL reconciliations."""
        for record in self:
            if not record.entry:
                record.invoices_count = 0
                continue

            await record.fetch_related("entry", "entry__lines", "entry__lines__account")
            pay_line_ids = [
                l.id for l in (record.entry.lines or []) if l.account and l.account.type in ("Receivable", "Payable")
            ]
            if not pay_line_ids:
                record.invoices_count = 0
                continue

            Reconciliation = get_model("Reconciliation")
            count = await Reconciliation.filter(
                Q(debit_line__in=pay_line_ids) | Q(credit_line__in=pay_line_ids)
            ).count()
            record.invoices_count = count

    async def get_display_name(self):
        self.display_name = self.number or str(self.id)

    @Model.ui_effect("currency", "date")
    async def update_exchange_rate(self):
        """Update exchange rate when currency or date changes."""
        if self.currency and self.date and self.company:
            await self.fetch_related("currency", "company", "company__currency")
            company_currency = self.company.currency
            if company_currency and self.currency.id != company_currency.id:
                CurrencyRate = get_model("CurrencyRate")
                self.exchange_rate = await CurrencyRate.get_rate(self.currency.id, self.company.id, self.date)
            else:
                self.exchange_rate = 1.0

    async def post(self):
        """
        Post the payment and create journal entry.

        Journal Entry structure:
        - Receive (Customer Payment): Debit Bank, Credit Receivable
        - Send (Vendor Payment): Debit Payable, Credit Bank
        """
        if self.state != "Draft":
            raise UserError("Only draft payments can be posted.")

        env = env_ctx.get()

        # Fetch required related fields
        await self.fetch_related(
            "journal",
            "journal__numbering_sequence",
            "journal__default_account",
            "journal__payment_debit_account",
            "journal__payment_credit_account",
            "company",
            "company__currency",
            "currency",
            "contact",
        )

        if not self.journal:
            raise UserError("Journal is required to post this payment.")

        if not self.journal.default_account:
            raise UserError("Journal must have a default account configured (Bank/Cash account).")

        # Generate payment number
        if not self.number or self.number == "New":
            if not self.journal.numbering_sequence:
                raise UserError("Journal must have a numbering sequence configured.")
            self.number = await self.journal.numbering_sequence.generate_sequence(self.date)

        # Get currency rounding
        payment_rounding = self.currency.rounding if self.currency else 0.01
        company_currency = self.company.currency
        company_rounding = company_currency.rounding if company_currency else 0.01
        exchange_rate = self.exchange_rate or 1.0

        is_multi_currency = company_currency and self.currency and self.currency.id != company_currency.id

        # Round amounts
        payment_amount = round_float(self.total_amount or 0, rounding=payment_rounding)
        company_amount = round_float(payment_amount * exchange_rate, rounding=company_rounding)

        # Get counterpart account from journal configuration
        if self.type == "Receive":
            counterpart_account = self.journal.payment_debit_account
            if not counterpart_account:
                raise UserError(
                    "Journal must have an Outstanding Receipts Account configured "
                    "(Receivable account for customer payments)."
                )
        else:
            counterpart_account = self.journal.payment_credit_account
            if not counterpart_account:
                raise UserError(
                    "Journal must have an Outstanding Payments Account configured "
                    "(Payable account for vendor payments)."
                )

        bank_account = self.journal.default_account

        # Create journal entry
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")

        journal_entry = await JournalEntry.create(
            number=self.number,
            date=self.date,
            journal=self.journal.id,
            state="Draft",
            reference=f"Payment {self.number}",
            currency=self.currency.id if self.currency else None,
        )

        # Create journal entry lines
        # Note: All lines must have the same fields for bulk_create
        lines = []
        payment_label = f"Payment {self.number}" if self.number else "Payment"
        if self.type == "Receive":
            # Customer Payment: Debit Bank, Credit Receivable
            lines.append(
                {
                    "entry": journal_entry.id,
                    "account": bank_account.id,
                    "contact": None,  # Bank line has no contact
                    "label": payment_label,
                    "debit": company_amount,
                    "credit": 0.0,
                    "amount_currency": payment_amount if is_multi_currency else None,
                }
            )
            lines.append(
                {
                    "entry": journal_entry.id,
                    "account": counterpart_account.id,
                    "contact": self.contact.id,
                    "label": payment_label,
                    "debit": 0.0,
                    "credit": company_amount,
                    "amount_currency": -payment_amount if is_multi_currency else None,
                }
            )
        else:
            # Vendor Payment: Debit Payable, Credit Bank
            lines.append(
                {
                    "entry": journal_entry.id,
                    "account": counterpart_account.id,
                    "contact": self.contact.id,
                    "label": payment_label,
                    "debit": company_amount,
                    "credit": 0.0,
                    "amount_currency": payment_amount if is_multi_currency else None,
                }
            )
            lines.append(
                {
                    "entry": journal_entry.id,
                    "account": bank_account.id,
                    "contact": None,  # Bank line has no contact
                    "label": payment_label,
                    "debit": 0.0,
                    "credit": company_amount,
                    "amount_currency": -payment_amount if is_multi_currency else None,
                }
            )

        await JournalEntryLine.create(lines)
        await journal_entry.post()

        # Mark payment as posted
        self.state = "Posted"
        self.entry = journal_entry
        await self.save()

    async def cancel(self):
        """
        Cancel the payment, undoing any reconciliations and reverting document state.
        """
        if self.state == "Cancelled":
            raise UserError("Payment is already cancelled.")

        # Delete all reconciliations involving this payment's JEL lines
        await self.fetch_related("entry", "entry__lines", "entry__lines__account")
        if self.entry:
            Reconciliation = get_model("Reconciliation")
            pay_line_ids = [
                l.id for l in (self.entry.lines or []) if l.account and l.account.type in ("Receivable", "Payable")
            ]
            if pay_line_ids:
                recons = await Reconciliation.filter(
                    Q(debit_line__in=pay_line_ids) | Q(credit_line__in=pay_line_ids)
                ).all()
                for recon in recons:
                    await recon.unlink()

        # Cancel the associated journal entry if exists
        if self.entry:
            await self.fetch_related("entry")
            if self.entry.state == "Posted":
                await self.entry.cancel()

        self.state = "Cancelled"
        await self.save()

    async def reset(self):
        """Reset the payment to draft."""
        if self.state != "Cancelled":
            raise UserError("Only cancelled payments can be reset.")
        self.state = "Draft"
        await self.save()

    async def action_view_entry(self):
        """Open the linked journal entry."""
        await self.fetch_related("entry")
        if not self.entry:
            raise UserError("No journal entry linked to this payment.")
        return await get_action(
            model="JournalEntry",
            record_id=self.entry.id,
        )

    async def action_view_invoices(self):
        """Open list of invoices/bills linked to this payment via JEL reconciliations."""
        await self.fetch_related("entry", "entry__lines", "entry__lines__account")
        if not self.entry:
            raise UserError("No journal entry linked to this payment.")

        Reconciliation = get_model("Reconciliation")
        pay_line_ids = [
            l.id for l in (self.entry.lines or []) if l.account and l.account.type in ("Receivable", "Payable")
        ]

        if not pay_line_ids:
            return await get_action(model="FinancialDocument", global_filter="Q(id__eq=-1)")

        # Find opposite JEL lines and trace to FinancialDocuments
        recons = (
            await Reconciliation.filter(Q(debit_line__in=pay_line_ids) | Q(credit_line__in=pay_line_ids))
            .prefetch_related("debit_line", "credit_line")
            .all()
        )

        pay_id_set = set(pay_line_ids)
        opposite_entry_ids = set()
        for recon in recons:
            dl_id = recon.debit_line.id
            cl_id = recon.credit_line.id
            opp = recon.credit_line if dl_id in pay_id_set else recon.debit_line
            if opp:
                await opp.fetch_related("entry")
                if opp.entry:
                    opposite_entry_ids.add(opp.entry.id)

        if not opposite_entry_ids:
            return await get_action(model="FinancialDocument", global_filter="Q(id__eq=-1)")

        FinancialDocument = get_model("FinancialDocument")
        docs = await FinancialDocument.filter(entry__in=list(opposite_entry_ids)).all()
        doc_ids = [d.id for d in docs]

        return await get_action(
            model="FinancialDocument",
            global_filter=f"Q(id__in={doc_ids})" if doc_ids else "Q(id__eq=-1)",
        )
