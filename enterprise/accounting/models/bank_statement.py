# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from datetime import date


class BankStatement(Model):
    _verbose_name = "Bank Statement"
    _order_by = ["date_to DESC", "id DESC"]

    # Freeze a reconciled statement; only the state field stays editable so
    # action_reset_to_draft (non-elevated) can re-open it.
    _controlled_edits = [{
        "exclusions": ["state"],
        "condition": "Q(state__in=['Reconciled'])",
    }]
    _track = True
    _collaborate = True

    name = Char(
        max_length=100,
        description="Name",
        required=True,
    )
    journal = ManyToOne(
        "Journal",
        related_name="bank_statements",
        required=True,
        on_delete="RESTRICT",
        description="Bank/Cash Account",
        filter="Q(type__in=['Bank', 'Cash'])",
    )
    date_from = Date(
        description="Start Date",
        required=True,
    )
    date_to = Date(
        description="End Date",
        required=True,
    )
    opening_balance = Monetary(
        description="Opening Balance",
        currency_field="currency",
    )
    closing_balance = Monetary(
        description="Closing Balance",
        currency_field="currency",
    )
    computed_balance = Monetary(
        description="Computed Balance",
        currency_field="currency",
        calculate="calculate_computed_balance",
        store=True,
    )
    gl_balance = Monetary(
        description="Bank Ledger Balance",
        hint="Balance of the bank's general-ledger account (posted entries) up to the end date. "
        "Once every line is reconciled this should equal the statement's closing balance.",
        currency_field="currency",
        calculate="calculate_gl_balance",
        store=False,
    )
    currency = ManyToOne(
        "Currency",
        related_name="bank_statements",
        on_delete="RESTRICT",
        description="Currency",
        # The bank account's (its journal's) currency, else its company's — however the
        # statement was made (the form, a bank feed, an import), and still editable.
        calculate="compute_currency",
        store=True,
        readonly=False,
    )
    company = ManyToOne(
        "Company",
        related_name="bank_statements",
        required=True,
        on_delete="CASCADE",
        description="Company",
        default=lambda self: get_user_company(self),
    )
    state = Selection(
        choices=["Draft", "Processing", "Reconciled"],
        description="State",
        default="Draft",
        max_length=20,
    )
    lines = OneToMany(
        related_model="BankStatementLine",
        related_name="statement",
    )

    @Model.calculate("lines", "lines__amount", "opening_balance")
    async def calculate_computed_balance(self):
        for record in self:
            total = sum(line.amount for line in (record.lines or []))
            record.computed_balance = record.opening_balance + total

    @Model.calculate("journal", "date_to")
    async def calculate_gl_balance(self):
        """Balance of the bank's GL account (posted entries) as of the end date.

        With the outstanding-funds flow, reconciliation is what debits/credits the bank
        account, so this ties to the statement closing balance once every line is matched.

        ONE query for the page. Each statement has its own cut-off date, so the totals cannot
        simply be grouped per account — but a balance "as of" a date is the running sum of the
        days up to it, so the movements are fetched once per (account, company, day) and
        accumulated per statement here.
        """
        records = [record for record in self]
        for record in records:
            record.gl_balance = 0.0

        await self.fetch_related("journal__default_account", "company")
        scoped = {}
        for record in records:
            account = record.journal.default_account if record.journal else None
            if not account or not record.date_to:
                continue
            scoped[record.id] = (account.id, record.company.id if record.company else None, record.date_to)
        if not scoped:
            return

        accounts = {account_id for account_id, _company, _date in scoped.values()}
        latest = max(date_to for _account, _company, date_to in scoped.values())
        base = Q(account__in=list(accounts)) & Q(entry__state="Posted") & Q(entry__date__lte=latest)
        companies = {company for _account, company, _date in scoped.values() if company}
        if companies:
            base = base & Q(company__in=list(companies))

        rows = (
            await get_model("JournalEntryLine")
            .filter(base)
            .order_by()
            .annotate(debit_total=Sum("debit"), credit_total=Sum("credit"))
            .group_by("account__id", "company__id", "entry__date")
            .all()
        )

        for record in records:
            key = scoped.get(record.id)
            if not key:
                continue
            account_id, company_id, date_to = key
            balance = 0.0
            for row in rows:
                if row["account__id"] != account_id:
                    continue
                if company_id is not None and row["company__id"] != company_id:
                    continue
                if row["entry__date"] > date_to:
                    continue
                # Postgres sums a numeric column to Decimal, and `balance` is a float —
                # `float += Decimal` raises. `gl_balance` is Monetary (float-backed), so
                # convert at the boundary, the way every other aggregate read here does.
                balance += float(row.get("debit_total") or 0) - float(
                    row.get("credit_total") or 0
                )
            record.gl_balance = balance

    @Model.calculate("journal")
    async def compute_currency(self):
        await self.fetch_related(
            "journal", "journal__currency", "journal__company", "journal__company__currency"
        )
        fallback = None
        for record in self:
            journal = record.journal
            if journal and journal.currency:
                record.currency = journal.currency
            elif journal and journal.company and journal.company.currency:
                record.currency = journal.company.currency
            else:
                # No journal yet, or one shared by every company: the acting company's.
                if fallback is None:
                    fallback = await get_user_company_currency(record)
                record.currency = fallback

    async def action_import(cls):
        """Open the statement import from the Bank Statements list — importing adds a
        statement to that list, so it lives there rather than on a menu of its own."""
        return await get_action(identifier="bank_statement_import_action")

    async def action_start_processing(self):
        if self.state != "Draft":
            raise UserError("Only draft statements can be processed.")
        self.state = "Processing"
        await self.save()

    async def action_mark_reconciled(self):
        if self.state != "Processing":
            raise UserError("Only processing statements can be marked as reconciled.")

        await self.fetch_related("lines")
        unmatched = [line for line in (self.lines or []) if line.status == "Unmatched"]
        if unmatched:
            raise UserError(
                t_plural(
                    "Cannot reconcile: {count} unmatched line remaining.",
                    "Cannot reconcile: {count} unmatched lines remaining.",
                    count=len(unmatched),
                )
            )

        self.state = "Reconciled"
        await self.save()

    async def action_reset_to_draft(self):
        if self.state == "Draft":
            raise UserError("Statement is already in draft.")
        self.state = "Draft"
        await self.save()

    async def _default_get(cls, context=None):
        # Open with the journal this would have posted to (editable) rather than a
        # required blank — `Journal.resolve_default` already knows the answer.
        defaults = await super()._default_get(context)
        await get_model("Journal").apply_defaults(defaults, {"journal": 'Bank'})
        return defaults
