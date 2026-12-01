# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.utils import money_is_zero, round_float


class BankStatementLine(Model):
    _verbose_name = "Bank Statement Line"
    _name_field = "description"
    _order_by = ["date DESC", "id DESC"]

    # Freeze a matched line's data, but keep it reversible: action_unmatch runs
    # non-elevated on a Matched line and rewrites status/entry/payment to undo the
    # match, so those three fields stay editable.
    _controlled_edits = [{
        "exclusions": ["status", "entry", "payment"],
        "condition": "Q(status__in=['Matched'])",
    }]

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
        default=lambda self: company_today(),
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
        # The statement's, however the line arrived (typed, imported, a bank feed) — and
        # still editable for a line in another currency.
        calculate="compute_currency",
        store=True,
        readonly=False,
    )

    # For direct categorization (non-invoice transactions)
    account = ManyToOne(
        "Account",
        related_name="bank_statement_lines",
        on_delete="RESTRICT",
        description="Account",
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

    # An existing posted entry this line is the bank movement of — money that moved
    # through the bank account without a Payment record: a till's card takings booked by
    # its session close, salaries paid by a payroll run. Distinct from `entry`, which is
    # the line's OWN posting: unmatching clears this link and never cancels the entry.
    matched_entry = ManyToOne(
        "JournalEntry",
        related_name="bank_statement_matches",
        on_delete="SET NULL",
        description="Matched Entry",
        hint="The posted entry this bank line is the movement of, when no payment records it.",
    )

    company = ManyToOne(
        "Company",
        related_name="bank_statement_lines",
        on_delete="CASCADE",
        description="Company",
        related_field="statement__company",
    )

    @Model.calculate("statement")
    async def compute_currency(self):
        await self.fetch_related("statement", "statement__currency")
        fallback = None
        for record in self:
            if record.statement and record.statement.currency:
                record.currency = record.statement.currency
                continue
            if fallback is None:
                fallback = await get_user_company_currency(record)
            record.currency = fallback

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
            "company",
            "company__currency",
        )

        journal = self.statement.journal
        if not journal.default_account:
            raise UserError("Journal must have a default account (Bank/Cash account).")

        bank_account = journal.default_account
        category_account = self.account

        # Resolve company-currency amount. `debit`/`credit` are always in company
        # currency; `amount` is in the statement's currency, so convert when they differ
        # and carry the foreign amount on `amount_currency`.
        company_currency = self.company.currency
        company_rounding = company_currency.rounding if company_currency else 0.01
        line_currency = self.currency or company_currency
        is_multi_currency = bool(
            company_currency and line_currency and line_currency.id != company_currency.id
        )

        foreign_amount = abs(self.amount)
        if is_multi_currency:
            CurrencyRate = get_model("CurrencyRate")
            rate = await CurrencyRate.get_rate(
                line_currency.id, self.company.id, self.date, required=True
            )
            company_amount = round_float(foreign_amount * rate, rounding=company_rounding)
        else:
            company_amount = round_float(foreign_amount, rounding=company_rounding)

        line_currency_id = line_currency.id if line_currency else None

        # Create journal entry
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")

        # Draft first, posted through `post()` like every other entry: creating it already
        # Posted skipped the balance check and never gave it a number.
        entry = await JournalEntry.create(
            date=self.date,
            journal=journal.id,
            state="Draft",
            reference=self.description or self.reference,
            currency=line_currency_id,
        )

        def _line(account_id, debit, credit, label, amount_currency):
            return {
                "entry": entry.id,
                "account": account_id,
                "debit": debit,
                "credit": credit,
                "label": label,
                "contact": self.contact.id if self.contact else None,
                "currency": line_currency_id if is_multi_currency else None,
                "amount_currency": amount_currency if is_multi_currency else None,
            }

        if self.amount > 0:
            # Deposit: Debit Bank, Credit Income/Category
            lines = [
                _line(bank_account.id, company_amount, 0.0, self.description or "Deposit", foreign_amount),
                _line(category_account.id, 0.0, company_amount, self.description or "Deposit", -foreign_amount),
            ]
        else:
            # Withdrawal: Debit Expense/Category, Credit Bank
            lines = [
                _line(category_account.id, company_amount, 0.0, self.description or "Withdrawal", foreign_amount),
                _line(bank_account.id, 0.0, company_amount, self.description or "Withdrawal", -foreign_amount),
            ]

        await JournalEntryLine.create(lines)
        await entry.post()

        self.entry = entry
        self.status = "Matched"
        await self.save()

    async def match_to_payment(self, payment_id, difference_account_id=None):
        """
        Match this statement line to an existing payment.

        When the payment used the outstanding-funds flow (its cash landed in an
        Outstanding in-transit account), this posts the second leg of the cycle —
        moving the money from Outstanding to the Bank GL account and booking any
        bank charge / FX difference between the statement and the payment. When the
        payment posted straight to Bank, the match is purely informational.
        """
        if self.status == "Matched":
            raise UserError("This line is already matched.")

        Payment = get_model("Payment")
        payment = await Payment.filter(id=payment_id).first()

        if not payment:
            raise MissingError("Payment not found.")

        if payment.state != "Posted":
            raise UserError("Can only match to posted payments.")

        await self.check_payment_match(payment)

        self.payment = payment
        self.status = "Matched"
        if not self.contact:
            await payment.fetch_related("contact")
            if payment.contact:
                self.contact = payment.contact

        entry = await self._post_clearing_entry(payment, difference_account_id)
        if entry:
            self.entry = entry
        await self.save()

    async def match_to_entry(self, entry_id):
        """Match this line to a posted journal entry that moved the bank account without a
        payment — the session close of a till that took card payments, a payroll run's
        salary payment. Nothing is posted: the entry already put the money in the bank's
        ledger account, so the match only records that the statement shows it.

        Refused unless the entry is posted, moved THIS statement's bank account by exactly
        the line's amount, belongs to no payment, and is not already matched elsewhere.
        """
        if self.status == "Matched":
            raise UserError(t("This line is already matched."))
        entry = await get_model("JournalEntry").filter(id=entry_id).first()
        if entry is None:
            raise MissingError(t("Journal entry not found."))
        await self.fetch_related("statement", "statement__journal", "currency")
        movement = await self.bank_movement_of(entry, self.statement.journal)
        if movement is None:
            raise UserError(t("That entry does not move this bank account."))
        if entry.state != "Posted":
            raise UserError(t("Can only match to posted entries."))
        if await get_model("Payment").filter(entry=entry.id).exists():
            raise UserError(t("That entry belongs to a payment: match the payment instead."))
        taken = await get_model("BankStatementLine").filter(
            Q(matched_entry=entry.id) | Q(entry=entry.id)
        ).exists()
        if taken:
            raise UserError(t("That entry is already matched to a statement line."))
        if not money_is_zero(movement - float(self.amount), self.currency):
            raise UserError(t(
                "The entry moved the bank account by {movement}, not by this line's {amount}.",
                movement=format_monetary(movement, self.currency, locale=await ambient_number_locale()), amount=format_monetary(self.amount, self.currency, locale=await ambient_number_locale()),
            ))
        self.matched_entry = entry
        self.status = "Matched"
        await self.save()

    async def bank_movement_of(cls, entry, journal):
        """How much ``entry`` moved ``journal``'s bank account (debit − credit, company
        currency), or None when it does not touch it."""
        await journal.fetch_related("default_account")
        if not journal.default_account:
            return None
        lines = await get_model("JournalEntryLine").filter(
            entry=entry.id, account=journal.default_account.id
        ).all()
        if not lines:
            return None
        return round(sum(float(l.debit) - float(l.credit) for l in lines), 6)

    async def check_payment_match(self, payment):
        """Refuse a payment this statement line cannot be the bank movement of.

        Enforced here, on the one method every matching door goes through (manual match,
        auto-match, the workbench), because the candidate list on screen is only a
        suggestion — the server is what has to say no:

        * a payment is ONE bank movement, so it matches at most one statement line —
          matching it twice cleared the same money into the bank twice;
        * it must have gone through THIS statement's journal — another bank account's
          payment never touched this one;
        * it must move money the same way — a withdrawal matched to a receipt moved the
          bank ledger UP by the amount that left it.
        """
        await self.fetch_related("statement", "statement__journal")
        await payment.fetch_related("journal")
        reference = payment.number or str(payment.id)
        BankStatementLine = get_model("BankStatementLine")
        if await BankStatementLine.filter(Q(payment=payment.id) & ~Q(id=self.id)).exists():
            raise UserError(
                t("Payment {payment} is already matched to another bank statement line.", payment=reference)
            )
        statement_journal = self.statement.journal if self.statement else None
        if not statement_journal or payment.journal_id != statement_journal.id:
            raise UserError(
                t(
                    "Payment {payment} went through {journal}, not {statement_journal}, so it "
                    "is not a movement on this statement.",
                    payment=reference,
                    journal=payment.journal.display_name if payment.journal else "",
                    statement_journal=statement_journal.display_name if statement_journal else "",
                )
            )
        is_deposit = self.amount > 0
        if is_deposit != (payment.type == "Receive"):
            raise UserError(
                t(
                    "A deposit can only be matched to money received, and a withdrawal to "
                    "money sent — payment {payment} goes the other way.",
                    payment=reference,
                )
            )

    async def _resolve_bank_fees_account(self, company_id, override_id=None):
        """Resolve the account that absorbs bank-charge / FX differences during
        reconciliation: the account picked for THIS difference, else the company's
        `bank_charges` role (Setup → Key Accounts). Never forces the user to configure
        it up front."""
        Account = get_model("Account")
        if override_id:
            acct = await Account.filter(id=override_id).first()
            if acct:
                return acct
        return await Account.resolve_role("bank_charges", company_id=company_id, required=True)

    async def _post_clearing_entry(self, payment, difference_account_id=None):
        """Post the Outstanding→Bank clearing leg and reconcile the outstanding
        lines so the in-transit account nets to zero. Returns the created entry, or
        None when the payment posted straight to Bank (nothing to clear)."""
        await payment.fetch_related(
            "journal",
            "journal__default_account",
            "journal__payment_debit_account",
            "journal__payment_credit_account",
            "entry",
            "entry__lines",
            "entry__lines__account",
            "company",
            "company__currency",
            "currency",
        )
        journal = payment.journal
        bank_account = journal.default_account
        outstanding_account = (
            journal.payment_debit_account if payment.type == "Receive" else journal.payment_credit_account
        )
        if not bank_account or not outstanding_account or not payment.entry:
            return None
        if outstanding_account.type in ("Receivable", "Payable"):
            # Not an in-transit account (a journal set up with the receivable/payable
            # there): the payment's open control-account balance is the customer's or
            # vendor's, and is never the bank's to clear.
            return None

        out_lines = [
            l
            for l in (payment.entry.lines or [])
            if l.account and l.account.id == outstanding_account.id and not money_is_zero(l.amount_residual, payment.company.currency)
        ]
        if not out_lines:
            # Payment went straight to Bank (outstanding-funds flow was off); the
            # match is informational only — no accounting to post.
            return None

        company_currency = payment.company.currency
        company_rounding = company_currency.rounding if company_currency else 0.01

        # Gross still sitting in the outstanding account (company currency).
        gross = round_float(sum(abs(l.amount_residual) for l in out_lines), rounding=company_rounding)

        # Actual bank movement from the statement, converted to company currency.
        line_currency = self.currency or company_currency
        statement_amount = abs(self.amount)
        if company_currency and line_currency and line_currency.id != company_currency.id:
            CurrencyRate = get_model("CurrencyRate")
            rate = await CurrencyRate.get_rate(
                line_currency.id, payment.company.id, self.date, required=True
            )
            bank_amount = round_float(statement_amount * rate, rounding=company_rounding)
        else:
            bank_amount = round_float(statement_amount, rounding=company_rounding)

        diff = round_float(gross - bank_amount, rounding=company_rounding)
        is_receive = payment.type == "Receive"

        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        Reconciliation = get_model("Reconciliation")

        entry = await JournalEntry.create(
            date=self.date,
            journal=journal.id,
            state="Draft",
            reference=f"Bank reconciliation - {payment.number}",
            currency=company_currency.id if company_currency else None,
        )

        label = f"Cleared - {payment.number}"
        lines = [
            # Bank leg: the cash that actually moved at the bank.
            {
                "entry": entry.id,
                "account": bank_account.id,
                "debit": bank_amount if is_receive else 0.0,
                "credit": 0.0 if is_receive else bank_amount,
                "label": label,
            },
            # Outstanding leg: drain the in-transit account by the full gross.
            {
                "entry": entry.id,
                "account": outstanding_account.id,
                "debit": 0.0 if is_receive else gross,
                "credit": gross if is_receive else 0.0,
                "label": label,
            },
        ]

        # Difference (netted bank charge / FX at clearing) so the entry balances.
        if not money_is_zero(diff, company_currency):
            fee_account = await self._resolve_bank_fees_account(payment.company.id, difference_account_id)
            # Receive: gross>bank → expense (debit); gross<bank → gain (credit).
            # Send:    gross>bank → gain (credit);   gross<bank → expense (debit).
            expense_side_debit = diff > 0 if is_receive else diff < 0
            amt = abs(diff)
            lines.append(
                {
                    "entry": entry.id,
                    "account": fee_account.id,
                    "debit": amt if expense_side_debit else 0.0,
                    "credit": 0.0 if expense_side_debit else amt,
                    "label": f"Bank charges - {payment.number}",
                }
            )

        await JournalEntryLine.create(lines)
        await entry.post()

        # Reconcile the clearing entry's outstanding line against the payment's
        # outstanding line(s) so the in-transit account nets to zero.
        await entry.fetch_related("lines", "lines__account")
        clearing_out_line = next(l for l in entry.lines if l.account and l.account.id == outstanding_account.id)
        for pay_line in out_lines:
            amount = round_float(abs(pay_line.amount_residual), rounding=company_rounding)
            if money_is_zero(amount, company_currency):
                continue
            if is_receive:
                d_line, c_line = pay_line, clearing_out_line  # payment debit ↔ clearing credit
            else:
                d_line, c_line = clearing_out_line, pay_line  # clearing debit ↔ payment credit
            await Reconciliation.create(
                debit_line=d_line.id,
                credit_line=c_line.id,
                amount=amount,
                currency=company_currency.id if company_currency else None,
                exchange_rate=1.0,
                date=self.date,
            )
        return entry

    async def _reverse_clearing_entry(self):
        """Undo the Outstanding→Bank clearing entry created at match time, re-opening
        the payment's outstanding residual so the line can be matched again."""
        await self.fetch_related("entry", "entry__lines")
        entry = self.entry
        if entry is None:
            return
        line_ids = [l.id for l in (entry.lines or [])]
        Reconciliation = get_model("Reconciliation")
        if line_ids:
            recons = await Reconciliation.filter(Q(debit_line__in=line_ids) | Q(credit_line__in=line_ids)).all()
            for recon in recons:
                await recon.unlink()
        await entry.fetch_related()
        if entry.state == "Posted":
            await entry.cancel()

    async def action_unmatch(self):
        """
        Remove the match from this statement line.
        """
        if self.status != "Matched":
            raise UserError("This line is not matched.")

        # Both branches below decide on these two and then work through them, so resolve
        # them up front rather than relying on a caller having loaded them.
        await self.fetch_related("payment", "entry", "matched_entry")

        # Matched to an entry that posted by itself: the link goes, the entry stays.
        if self.matched_entry:
            self.matched_entry = None
            self.status = "Unmatched"
            await self.save()
            return

        # Payment match: reverse the clearing entry (if one was posted), then unlink.
        if self.payment:
            if self.entry:
                await self._reverse_clearing_entry()
                self.entry = None
            self.payment = None
            self.status = "Unmatched"
            await self.save()
            return

        # Direct categorization entry. It is this line's own entry — it can't be cancelled
        # from the journal entry form — so unmatching cancels it, as the payment branch
        # cancels its clearing entry. (This used to refuse and send the user to cancel the
        # entry by hand, the very path that left a line Matched to a dead entry.)
        if self.entry:
            await self._reverse_clearing_entry()
            self.entry = None

        self.status = "Unmatched"
        await self.save()
