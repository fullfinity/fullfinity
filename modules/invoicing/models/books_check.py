# SPDX-License-Identifier: Apache-2.0
"""Books must reconcile: the cross-checks accounting has built in, encoded once.

Double entry is self-checking. Every posted entry balances, so the trial balance is zero;
every subledger (open items, cost layers, schedules) is a second account of a figure the
general ledger also holds. When a calculation anywhere is wrong — a valuation, a landed
cost split, a deferral schedule, an exchange difference — one of these pairs stops
agreeing. So a check compares two figures that must be equal by construction, and needs
no expected number per feature.

`BooksCheck.run(company_id)` returns a list of discrepancies, each a dict::

    {
        "check": "Journal entry balance",        # readable, translated
        "subject": "MISC/2026/0007",             # what disagreed
        "first_label": "Debit", "first": 100.0,  # the two figures that must agree
        "second_label": "Credit", "second": 99.0,
        "difference": 1.0,                       # first − second
        "model": "JournalEntry", "record_ids": [42],
        "company_id": 1,
    }

Modules that own a subledger add their checks by extending this model
(`__inherit__ = "BooksCheck"`) and overriding `checks(cls, company)` — call `super()` and
append. One registry: the composed class, never a hand-kept list.

Two figures disagree when they differ by more than half the smallest unit of the currency
they are kept in — the precision the books are kept to, not a loose epsilon.
"""

from fullfinity.engine.base import *
from fullfinity.engine.Q import Sum


class BooksCheck(Model):
    _verbose_name = "Books Check"
    _transient = True

    # ------------------------------------------------------------------ entry points
    async def run(cls, company_id):
        """Every discrepancy in one company's books, as a list of dicts (see the module
        docstring). An empty list means everything that must agree, agrees."""
        company = await get_model("Company").filter(id=company_id).prefetch_related("currency").first()
        if company is None:
            raise MissingError(t("Company {id} does not exist.", id=company_id))
        with as_company(company.id):
            return await cls.checks(company)

    async def checks(cls, company):
        """The checks to run for `company` (already in force via `as_company`). Extend with
        `super()` and append: ``found = await super().checks(company)``."""
        found = []
        found += await cls._check_posted_entries_balance(company)
        found += await cls._check_trial_balance(company)
        found += await cls._check_open_items(company)
        return found

    async def action_check_books(self):
        """Run every check for the company being acted for and report the outcome."""
        env = env_ctx.get()
        found = await self.run(env.company_id)
        if not found:
            return {"type": "notify", "color": "green", "message": t("The books reconcile: every check agrees.")}
        names = summarize_list(sorted({item["check"] for item in found}))
        return {
            "type": "notify",
            "color": "red",
            "message": t_plural(
                "{count} discrepancy found: {checks}.",
                "{count} discrepancies found: {checks}.",
                count=len(found),
                checks=names,
            ),
        }

    # ------------------------------------------------------------------ helpers
    def tolerance(cls, currency):
        """Half the smallest unit of `currency`: two amounts kept in it agree within this."""
        rounding = currency.rounding if currency is not None else 0.01
        return rounding / 2

    def compare(cls, company, check, subject, first_label, first, second_label, second,
                model, record_ids, currency=None):
        """A one-item list holding the discrepancy when `first` and `second` disagree beyond
        the tolerance of `currency` (the company's when not given), else an empty list."""
        first = float(first)
        second = float(second)
        if abs(first - second) <= cls.tolerance(currency if currency is not None else company.currency):
            return []
        return [{
            "check": check,
            "subject": subject,
            "first_label": first_label,
            "first": first,
            "second_label": second_label,
            "second": second,
            "difference": first - second,
            "model": model,
            "record_ids": list(record_ids),
            "company_id": company.id,
        }]

    async def account_balance(cls, company, account_ids):
        """Posted balance (debit − credit) of `account_ids` in `company`'s currency."""
        if not account_ids:
            return 0.0
        lines = get_model("JournalEntryLine").filter(
            company=company.id, entry_state="Posted", account__in=list(account_ids)
        )
        return float(await lines.sum("debit")) - float(await lines.sum("credit"))

    # ------------------------------------------------------------------ checks
    async def _check_posted_entries_balance(cls, company):
        """Every posted entry: Σ debit = Σ credit (company currency)."""
        rows = (
            await get_model("JournalEntryLine")
            .filter(company=company.id, entry_state="Posted")
            .order_by()
            .annotate(debit_total=Sum("debit"), credit_total=Sum("credit"))
            .group_by("entry__id")
            .all()
        )
        found = []
        tolerance = cls.tolerance(company.currency)
        unbalanced = [
            row for row in rows
            if abs(float(row.get("debit_total") or 0.0) - float(row.get("credit_total") or 0.0)) > tolerance
        ]
        if not unbalanced:
            return found
        entries = {
            entry.id: entry
            for entry in await get_model("JournalEntry").filter(
                id__in=[row["entry__id"] for row in unbalanced]
            ).all()
        }
        for row in unbalanced:
            entry = entries.get(row["entry__id"])
            found += cls.compare(
                company, t("Journal entry balance"),
                (entry.number or entry.reference) if entry else str(row["entry__id"]),
                t("Debit"), row.get("debit_total") or 0.0,
                t("Credit"), row.get("credit_total") or 0.0,
                "JournalEntry", [row["entry__id"]],
            )
        return found

    async def _check_trial_balance(cls, company):
        """The company's trial balance: Σ debit = Σ credit over every posted line."""
        lines = get_model("JournalEntryLine").filter(company=company.id, entry_state="Posted")
        return cls.compare(
            company, t("Trial balance"), company.name,
            t("Total debit"), await lines.sum("debit"),
            t("Total credit"), await lines.sum("credit"),
            "Company", [company.id],
        )

    async def _check_open_items(cls, company):
        """Each reconcilable account (receivables, payables, outstanding receipts/payments):
        the open items — Σ unreconciled residual of its posted lines — equal its balance.

        A match settles a debit and a credit on the SAME account (enforced by
        `Reconciliation.create`) and takes the same amount off both, so it cannot move the
        sum. They part only when a match holds a line that is not posted, or a stored
        residual is stale — and then the aged balances no longer add up to the ledger.
        """
        rows = (
            await get_model("JournalEntryLine")
            .filter(company=company.id, entry_state="Posted", account__reconcile=True)
            .order_by()
            .annotate(debit_total=Sum("debit"), credit_total=Sum("credit"), residual=Sum("amount_residual"))
            .group_by("account__id")
            .all()
        )
        found = []
        disagreeing = []
        for row in rows:
            balance = float(row.get("debit_total") or 0.0) - float(row.get("credit_total") or 0.0)
            residual = float(row.get("residual") or 0.0)
            if abs(balance - residual) > cls.tolerance(company.currency):
                disagreeing.append((row["account__id"], balance, residual))
        if not disagreeing:
            return found
        accounts = {
            account.id: account
            for account in await get_model("Account").filter(
                id__in=[account_id for account_id, _b, _r in disagreeing]
            ).include_archived().all()
        }
        for account_id, balance, residual in disagreeing:
            account = accounts.get(account_id)
            found += cls.compare(
                company, t("Open items agree with the ledger"),
                f"{account.code} {account.name}" if account else str(account_id),
                t("Account balance"), balance,
                t("Open items"), residual,
                "Account", [account_id],
            )
        return found
