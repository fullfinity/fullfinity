from fullfinity.engine.base import *
from datetime import date


class BankStatementLine(Model):
    _verbose_name = "Bank Statement Line"
    _order_by = ["date DESC", "id DESC"]

    statement = ManyToOne(
        "BankStatement",
        related_name="lines",
        required=True,
        on_delete="CASCADE",
        description="Statement",
    )
    date = Date(
        description="Date",
        required=True,
        default=lambda self: date.today(),
    )
    description = Char(
        max_length=255,
        description="Description",
    )
    reference = Char(
        max_length=100,
        description="Reference",
        hint="External reference from bank",
    )
    amount = Monetary(
        description="Amount",
        required=True,
        currency_field="currency",
        hint="Positive for deposits, negative for withdrawals",
    )
    currency = ManyToOne(
        "Currency",
        related_name="bank_statement_lines",
        on_delete="RESTRICT",
        description="Currency",
    )

    # For direct categorization (non-invoice transactions)
    account = ManyToOne(
        "Account",
        related_name="bank_statement_lines",
        on_delete="RESTRICT",
        description="Category",
        hint="Income/Expense account for this transaction",
    )
    contact = ManyToOne(
        "Contact",
        related_name="bank_statement_lines",
        on_delete="SET NULL",
        description="Contact",
    )

    # For matching to payments (invoice settlements)
    payment = ManyToOne(
        "Payment",
        related_name="statement_lines",
        on_delete="SET NULL",
        description="Matched Payment",
    )

    # Status tracking
    status = Selection(
        choices=["Unmatched", "Matched"],
        description="Status",
        default="Unmatched",
        max_length=20,
    )

    # Journal entry (created when posted)
    entry = ManyToOne(
        "JournalEntry",
        related_name="bank_statement_lines",
        on_delete="SET NULL",
        description="Journal Entry",
    )

    company = ManyToOne(
        "Company",
        related_name="bank_statement_lines",
        required=True,
        on_delete="CASCADE",
        description="Company",
        default=lambda self: get_user_company(self),
    )

    @Model.ui_effect("statement")
    async def on_statement_change(self):
        if self.statement:
            await self.statement.fetch_related("currency")
            if self.statement.currency:
                self.currency = self.statement.currency

    async def action_post(self):
        """
        Post the statement line, creating a journal entry for direct categorization.
        Only applicable for lines not matched to a payment.
        """
        if self.payment:
            raise UserError("This line is matched to a payment. The journal entry comes from the payment.")

        if self.entry:
            raise UserError("This line already has a journal entry.")

        if not self.account:
            raise UserError("Please set a category account before posting.")

        if not self.amount or self.amount == 0:
            raise UserError("Amount cannot be zero.")

        await self.fetch_related(
            "statement",
            "statement__journal",
            "statement__journal__default_account",
            "account",
            "currency",
            "contact",
        )

        journal = self.statement.journal
        if not journal.default_account:
            raise UserError("Journal must have a default account (Bank/Cash account).")

        bank_account = journal.default_account
        category_account = self.account

        # Create journal entry
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")

        entry = await JournalEntry.create(
            date=self.date,
            journal=journal.id,
            state="Posted",
            reference=self.description or self.reference,
            currency=self.currency.id if self.currency else None,
        )

        lines = []
        amount = abs(self.amount)

        if self.amount > 0:
            # Deposit: Debit Bank, Credit Income/Category
            lines.append(
                {
                    "entry": entry.id,
                    "account": bank_account.id,
                    "debit": amount,
                    "credit": 0.0,
                    "label": self.description or "Deposit",
                    "contact": self.contact.id if self.contact else None,
                }
            )
            lines.append(
                {
                    "entry": entry.id,
                    "account": category_account.id,
                    "debit": 0.0,
                    "credit": amount,
                    "label": self.description or "Deposit",
                    "contact": self.contact.id if self.contact else None,
                }
            )
        else:
            # Withdrawal: Debit Expense/Category, Credit Bank
            lines.append(
                {
                    "entry": entry.id,
                    "account": category_account.id,
                    "debit": amount,
                    "credit": 0.0,
                    "label": self.description or "Withdrawal",
                    "contact": self.contact.id if self.contact else None,
                }
            )
            lines.append(
                {
                    "entry": entry.id,
                    "account": bank_account.id,
                    "debit": 0.0,
                    "credit": amount,
                    "label": self.description or "Withdrawal",
                    "contact": self.contact.id if self.contact else None,
                }
            )

        await JournalEntryLine.create(lines)

        self.entry = entry
        self.status = "Matched"
        await self.save()

    async def match_to_payment(self, payment_id):
        """
        Match this statement line to an existing payment.
        Used for bank reconciliation.
        """
        if self.status == "Matched":
            raise UserError("This line is already matched.")

        Payment = get_model("Payment")
        payment = await Payment.filter(id=payment_id).first()

        if not payment:
            raise MissingError("Payment not found.")

        if payment.state != "Posted":
            raise UserError("Can only match to posted payments.")

        self.payment = payment
        self.status = "Matched"
        await self.save()

    async def action_unmatch(self):
        """
        Remove the match from this statement line.
        """
        if self.status != "Matched":
            raise UserError("This line is not matched.")

        # If matched to payment, just clear the link
        if self.payment:
            self.payment = None
            self.status = "Unmatched"
            await self.save()
            return

        # If has direct journal entry, we need to handle that
        if self.entry:
            await self.entry.fetch_related()
            if self.entry.state == "Posted":
                raise UserError("Cannot unmatch: journal entry is posted. Cancel the entry first.")
            self.entry = None

        self.status = "Unmatched"
        await self.save()
