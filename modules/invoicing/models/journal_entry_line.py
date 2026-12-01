# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import money_is_zero


class JournalEntryLine(Model):
    """
    Journal Entry Line - stores amounts in COMPANY BASE CURRENCY.

    Multi-currency accounting rules:
    - debit/credit: Always in company's base currency (for consistent reporting)
    - amount_currency: Original amount in document/transaction currency
    - currency: The currency of amount_currency (document currency)
    - company_currency: The company's base currency (for display formatting of debit/credit)

    Example: Invoice for 100 USD when company currency is EUR (rate 0.85):
    - amount_currency = 100 (USD)
    - currency = USD
    - debit or credit = 85 (EUR - company currency)
    - company_currency = EUR
    """

    _verbose_name = "Journal Entry Line"
    _name_field = "label"

    # A posted entry's lines ARE the books: changing one leaves a posted entry that no
    # longer balances, or no longer says what was posted. Frozen while the entry is Posted
    # or Cancelled (reset it to draft to change it); adding or removing a line is refused
    # by `create`/`delete` below, which the update freeze does not cover.
    _controlled_edits = [{"rows": True, "exclusions": [], "condition": "Q(entry_state__in=['Posted', 'Cancelled'])"}]
    entry = ManyToOne(
        "JournalEntry",
        related_name="lines",
        required=True,
        description="Journal Entry",
        on_delete="CASCADE",
    )
    account = ManyToOne(
        "Account",
        related_name="journal_entry_lines",
        required=True,
        description="Account",
        on_delete="RESTRICT",
    )
    contact = ManyToOne(
        "Contact",
        related_name="journal_entry_lines",
        description="Contact",
        on_delete="SET NULL",
    )
    # debit/credit are in COMPANY BASE CURRENCY (not document currency)
    # This enables correct summation across multi-currency transactions
    debit = Monetary(
        description="Debit",
        default=0.0,
        currency_field="company_currency",
        hint="Amount in company base currency",
    )
    credit = Monetary(
        description="Credit",
        default=0.0,
        currency_field="company_currency",
        hint="Amount in company base currency",
    )
    label = Char(
        max_length=255,
        required=True,
        description="Label",
    )
    # Document/transaction currency (what the original invoice/payment was in). Defaults to
    # the entry's currency — itself the company's unless the entry says otherwise — so a line
    # that moved no foreign money is plainly in the company's currency rather than in none.
    # (Revaluation reads company-currency and blank alike: neither is revalued.)
    currency = ManyToOne(
        "Currency",
        related_name="journal_entry_lines",
        description="Document Currency",
        hint="Currency the original transaction was made in",
        on_delete="SET NULL",
        default=lambda self: self._default_currency(),
    )
    # Original amount in document currency (before conversion)
    amount_currency = Monetary(
        description="Amount in Document Currency",
        default=0.0,
        currency_field="currency",
        hint="Original amount in document currency (positive for debit, negative for credit)",
    )
    # Company's base currency (for formatting debit/credit)
    company_currency = ManyToOne(
        "Currency",
        related_name="company_currency_journal_entry_lines",
        description="Company Currency",
        related_field="entry__company_currency",
        hint="Company's base currency used for debit/credit amounts",
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="journal_entry_lines",
        description="Company",
        related_field="entry__company",
        on_delete="CASCADE",
    )
    entry_state = Selection(
        choices=["Draft", "Posted", "Cancelled"],
        description="Entry State",
        related_field="entry__state",
    )
    due_date = Date(
        description="Due Date",
        hint="Payment due date for receivable/payable lines",
    )

    # Tax linkage — set only on tax lines (NULL on revenue/expense/receivable
    # lines). Lets tax reports aggregate the exact tax and its taxable base per
    # period instead of guessing from the GL account.
    tax = ManyToOne(
        "Tax",
        related_name="journal_entry_lines",
        description="Tax",
        on_delete="SET NULL",
        hint="The tax this line represents (set on tax lines only)",
    )
    # Which component of its tax this line books — CGST or SGST of an Indian GST — read off
    # the tax's distribution line for the account it was booked to (or that line's refund or
    # owed account). Worked out here once, for every poster alike (invoices, tills, expenses,
    # entries made by hand), so a return can report each component in its own column.
    # Blank for a tax that is not split, or when the account matches no single component.
    tax_component = Char(
        max_length=64,
        description="Tax Component",
        calculate="compute_tax_component",
        store=True,
    )
    # Whether this tax line books a share of its tax the business keeps rather than owes
    # (`TaxDistribution.kept` — a flat-rate farmer's flat-rate input tax): the return
    # reports its base but not its amount. Read off the tax's distribution lines for the
    # account it was booked to, once, like `tax_component` — so editing the tax later does
    # not change a return already filed.
    tax_kept = Boolean(
        description="Tax Kept by the Business",
        calculate="compute_tax_kept",
        store=True,
    )
    tax_base = Monetary(
        description="Tax Base",
        default=0.0,
        currency_field="company_currency",
        hint="Taxable base this tax was computed on, in company base currency (tax lines only); negative on a credit or debit note",
    )

    # What the line a tax line taxes sold — the product's supply type, blank when that line
    # had no product. A return that reports goods and services apart (the EU One-Stop Shop
    # return) reads it here; tax lines of the two kinds stay separate lines for it.
    supply_type = Selection(
        choices=["Goods", "Services"],
        description="Supply Type",
        hint="Whether the taxed line sold goods or services (tax lines only)",
    )

    # Which side of the return a tax line belongs to, when the poster KNOWS it. The return
    # otherwise reads the side off the journal (Sale/Purchase), which a tax line posted on
    # another journal cannot answer: an employee expense on the Miscellaneous journal is
    # reclaimable input tax whatever its tax "applies on", so its poster says so here.
    tax_side = Selection(
        choices=["Sale", "Purchase"],
        description="Tax Side",
        hint="Output (Sale) or input (Purchase) tax on the return. Blank: decided by the "
        "journal (tax lines only).",
    )

    # Reconciliation tracking
    matched_debits = OneToMany(
        "Reconciliation",
        related_name="debit_line",
        description="Matched as Debit",
        clone=False,
    )
    matched_credits = OneToMany(
        "Reconciliation",
        related_name="credit_line",
        description="Matched as Credit",
        clone=False,
    )
    amount_residual = Monetary(
        description="Residual Amount",
        currency_field="company_currency",
        calculate="compute_amount_residual",
        store=True,
        default=0.0,
        hint="Unreconciled amount in company currency",
    )
    reconciled = Boolean(
        description="Reconciled",
        calculate="compute_amount_residual",
        track=True,
        store=True,
        default=False,
    )

    async def create(cls, records):
        entry_ids = {record.get("entry") if isinstance(record.get("entry"), int) else record.get("entry").id
                     for record in records if record.get("entry")}
        if entry_ids:
            closed = await get_model("JournalEntry").filter(
                id__in=list(entry_ids), state__in=["Posted", "Cancelled"]
            ).exists()
            if closed:
                raise UserError(t("A line can't be added to a posted or cancelled journal entry. Reset it to draft first."))
        return await super().create(records)

    async def delete(cls, records):
        for record in records:
            if record.entry_state == "Posted":
                raise UserError(t("A line can't be removed from a posted journal entry. Cancel the entry instead."))
        return await super().delete(records)

    async def open_amounts(cls, line_ids, lock: bool = False) -> dict:
        """{line id: what is still open on it}, in company currency, never negative.

        One answer to "how much of this line can still be settled", read from the
        reconciliations themselves rather than the stored residual — inside the transaction
        that is creating them, the residual may not have been recomputed yet. A debit line's
        open amount is its balance less what has been matched against it as a debit; a
        credit line's is the mirror. A fully settled line is 0, not its full amount.

        `lock=True` takes the lines FOR UPDATE first (in id order, so two settlements never
        lock in opposite orders), so the answer stays true until this transaction ends —
        what stops two payments recorded at the same moment from both settling one invoice.
        """
        ids = sorted({i for i in line_ids if i})
        if not ids:
            return {}
        with elevate():
            query = cls.filter(id__in=ids).order_by("id ASC")
            if lock:
                query = query.select_for_update()
            lines = await query.all()
            Reconciliation = get_model("Reconciliation")
            matched_as_debit, matched_as_credit = {}, {}
            for rec in await Reconciliation.filter(debit_line__in=ids).all():
                matched_as_debit[rec.debit_line_id] = matched_as_debit.get(rec.debit_line_id, 0.0) + rec.amount
            for rec in await Reconciliation.filter(credit_line__in=ids).all():
                matched_as_credit[rec.credit_line_id] = matched_as_credit.get(rec.credit_line_id, 0.0) + rec.amount
        open_amounts = {}
        for line in lines:
            balance = line.debit - line.credit
            if balance >= 0:
                remaining = balance - matched_as_debit.get(line.id, 0.0) + matched_as_credit.get(line.id, 0.0)
            else:
                remaining = -balance - matched_as_credit.get(line.id, 0.0) + matched_as_debit.get(line.id, 0.0)
            open_amounts[line.id] = max(0.0, remaining)
        return open_amounts

    async def _default_currency(self):
        """The entry's currency, else the company's."""
        if self.entry_id:
            entry = await get_model("JournalEntry").filter(id=self.entry_id).prefetch_related("currency").first()
            if entry is not None and entry.currency is not None:
                return entry.currency
        return await get_company_currency(self)

    @Model.calculate(
        "debit",
        "credit",
        "matched_debits",
        "matched_debits__amount",
        "matched_credits",
        "matched_credits__amount",
        "account",
        "company_currency",
    )
    async def compute_amount_residual(self):
        for record in self:

            # Only compute for reconcilable accounts
            if not record.account or not record.account.reconcile:
                record.amount_residual = 0
                record.reconciled = False
                continue

            balance = record.debit - record.credit
            matched_debit_sum = sum(r.amount for r in (record.matched_debits or []))
            matched_credit_sum = sum(r.amount for r in (record.matched_credits or []))

            record.amount_residual = balance - matched_debit_sum + matched_credit_sum
            # THE stored answer to "is this item settled", in the company currency the
            # residual is stated in — the open-items reports and follow-ups filter on it.
            record.reconciled = money_is_zero(record.amount_residual, record.company_currency)

    @Model.calculate("tax", "account")
    async def compute_tax_component(self):
        """The component of its tax each tax line books: the one distribution line of that
        tax whose account, refund account or owed account is the line's account. One query
        for the whole set."""
        tax_ids = {record.tax_id for record in self if record.tax_id}
        components = {}
        if tax_ids:
            with elevate():
                lines = await get_model("TaxDistribution").filter(
                    tax__in=list(tax_ids), tax_component__isnull=False,
                ).all()
            for line in lines:
                if not (line.tax_component or "").strip():
                    continue
                for account_id in {line.account_id, line.refund_account_id, line.owed_account_id} - {None}:
                    key = (line.tax_id, account_id)
                    # Two components on one account cannot be told apart: neither is named.
                    components[key] = None if key in components and components[key] != line.tax_component else line.tax_component
        for record in self:
            record.tax_component = components.get((record.tax_id, record.account_id)) if record.tax_id else None

    @Model.calculate("tax", "account")
    async def compute_tax_kept(self):
        """Whether each tax line books a share of its tax the business keeps: every
        distribution line of that tax booked to the line's account (or refund account) is
        kept. One query for the whole set."""
        tax_ids = {record.tax_id for record in self if record.tax_id}
        kept = {}
        if tax_ids:
            with elevate():
                lines = await get_model("TaxDistribution").filter(tax__in=list(tax_ids)).all()
            for line in lines:
                for account_id in {line.account_id, line.refund_account_id} - {None}:
                    key = (line.tax_id, account_id)
                    # An account a kept and an owed share share is owed: never under-report.
                    kept[key] = kept.get(key, True) and bool(line.kept)
        for record in self:
            record.tax_kept = bool(record.tax_id) and kept.get((record.tax_id, record.account_id), False)

    @Model.validate("debit", "credit")
    async def validate_amounts(self):
        """
        Validate debit and credit amounts:
        - Debit must be >= 0 (no negative debits)
        - Credit must be >= 0 (no negative credits)
        """
        debit = self.debit if self.debit is not None else 0
        credit = self.credit if self.credit is not None else 0

        if debit < 0:
            raise UserError("Debit amount cannot be negative")
        if credit < 0:
            raise UserError("Credit amount cannot be negative")
