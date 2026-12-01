# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import currency_display_dict
from fullfinity.engine.utils import money_is_zero, round_float
from datetime import date as date_type


class PaymentMatchingData(Model):
    """
    Transient model backing the Payment Matching workbench.

    Reconciles a contact's open Receivable/Payable ledger items — invoices/charges
    (debit residual) against payments and credit notes (credit residual) — on the
    control account, creating Reconciliation records with partial allocation and an
    optional write-off for the shortfall. This is the ledger-level counterpart to
    Bank Reconciliation: it clears what a contact owes vs. what they have paid,
    rather than tying bank statement lines to payments.
    """

    _verbose_name = "Payment Matching"
    _transient = True

    _RECV_TYPES = ("Receivable", "Payable")

    contact = ManyToOne(
        "Contact",
        related_name="payment_matching_records",
        on_delete="SET NULL",
        description="Contact",
    )
    account = ManyToOne(
        "Account",
        related_name="payment_matching_records",
        on_delete="SET NULL",
        description="Account",
        hint="Optional: restrict to a single Receivable/Payable control account",
    )
    company = ManyToOne(
        "Company",
        related_name="payment_matching_records",
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
        description="Company",
    )

    async def _company_currency(self):
        await self.fetch_related("company", "company__currency")
        return self.company.currency if self.company else None

    async def _open_lines(self):
        """Open (unreconciled) Receivable/Payable lines for the contact."""
        JournalEntryLine = get_model("JournalEntryLine")
        flt = (
            Q(contact=self.contact_id)
            & Q(account__type__in=list(self._RECV_TYPES))
            & Q(account__reconcile=True)
            & Q(entry__state="Posted")
            & Q(reconciled=False)
        )
        if self.company_id:
            flt = flt & Q(company=self.company_id)
        if self.account_id:
            flt = flt & Q(account=self.account_id)
        return (
            await JournalEntryLine.filter(flt)
            .prefetch_related("account", "entry", "entry__journal", "contact", "company_currency")
            .order_by("due_date ASC", "id ASC")
            .all()
        )

    @Model.client_callable
    async def action_get_data(self):
        """Return the contact's open items split into debits (they owe) and credits
        (they have paid / been credited), plus a reconciliation summary."""
        if not self.contact_id:
            return {"debits": [], "credits": [], "summary": {}}

        lines = await self._open_lines()
        debits, credits = [], []
        currencies = {}
        for l in lines:
            residual = l.amount_residual
            if money_is_zero(residual, l.company_currency):
                continue
            item = {
                "id": l.id,
                "date": l.entry.date.isoformat() if l.entry and l.entry.date else "",
                "due_date": l.due_date.isoformat() if l.due_date else "",
                # What RAISED the entry (the invoice number, "Payment PAY-00003"), not the
                # ledger row's own number — a matching screen is looking for the document.
                "reference": (l.entry.reference or l.entry.number if l.entry else "") or "",
                "label": l.label or "",
                "account_id": l.account_id,
                "account_name": l.account.display_name if l.account else "",
                "residual": abs(residual),
                # Residuals are in the company's currency.
                "currency": currency_display_dict(l.company_currency),
            }
            (debits if residual > 0 else credits).append(item)
            currencies[l.company_currency.id if l.company_currency else None] = l.company_currency

        debit_total = round_float(sum(d["residual"] for d in debits), rounding=0.01)
        credit_total = round_float(sum(c["residual"] for c in credits), rounding=0.01)
        # The currency the totals are in: the one every item shares. Items of companies
        # keeping books in different currencies have no meaningful total, so none is named.
        (only,) = currencies.values() if len(currencies) == 1 else (None,)
        return {
            "debits": debits,
            "credits": credits,
            "currency": currency_display_dict(only),
            "summary": {
                "debit_total": debit_total,
                "credit_total": credit_total,
                "debit_count": len(debits),
                "credit_count": len(credits),
                "difference": round_float(debit_total - credit_total, rounding=0.01),
            },
        }

    @Model.client_callable
    async def action_match(
        self, debit_line_ids=None, credit_line_ids=None, write_off_account_id=None, write_off_label=None
    ):
        """Reconcile the selected debit lines against the selected credit lines,
        allocating oldest-first. Any remaining debit residual is written off to
        `write_off_account_id` when provided. Returns the total amount matched."""
        debit_line_ids = debit_line_ids or []
        credit_line_ids = credit_line_ids or []
        if not debit_line_ids or not credit_line_ids:
            raise UserError("Select at least one item on each side to match.")
        if not self.contact_id:
            raise UserError("Select a contact to match their items.")

        Reconciliation = get_model("Reconciliation")

        # The ids come from the client. Read them back through the same filter the
        # workbench lists with — this contact's open, posted, reconcilable control-account
        # lines in this company — so a stale screen or a hand-built request cannot match a
        # line that is not open, not this contact's, in another company, or already settled.
        open_lines = {l.id: l for l in await self._open_lines() if not money_is_zero(l.amount_residual, l.company_currency)}
        unknown = [i for i in list(debit_line_ids) + list(credit_line_ids) if i not in open_lines]
        if unknown:
            raise UserError(
                t("Some of the selected items are no longer open for this contact. Refresh and try again.")
            )
        debits = [open_lines[i] for i in debit_line_ids]
        credits = [open_lines[i] for i in credit_line_ids]
        if any(open_lines[i].amount_residual <= 0 for i in debit_line_ids) or any(
            open_lines[i].amount_residual >= 0 for i in credit_line_ids
        ):
            raise UserError(
                t("Pick items they owe on one side and items they have paid or been credited on the other.")
            )
        debits.sort(key=lambda l: (l.due_date or date_type.max, l.id))
        # Only lines on ONE account settle each other. A receivable and a payable for the
        # same contact are two separate balances; "matching" them closed an invoice
        # against a bill while both control accounts kept their amounts open.
        if not {d.account_id for d in debits} & {c.account_id for c in credits}:
            raise UserError(
                t("The selected items are on different accounts, so none of them can settle each other.")
            )

        company_currency = await self._company_currency()
        rounding = company_currency.rounding if company_currency else 0.01
        currency_id = company_currency.id if company_currency else None
        today = await company_today(self.company_id)   # matched on the company's day

        # Track remaining residual per line (in company currency) as we allocate.
        d_rem = {d.id: abs(d.amount_residual) for d in debits}
        c_rem = {c.id: abs(c.amount_residual) for c in credits}
        affected_line_ids = set()
        matched_total = 0.0

        for d in debits:
            for c in credits:
                if d_rem[d.id] <= 0:
                    break
                if c_rem[c.id] <= 0:
                    continue
                if c.account_id != d.account_id:
                    continue
                amt = round_float(min(d_rem[d.id], c_rem[c.id]), rounding=rounding)
                if amt <= 0:
                    continue
                # Debit-panel lines have a positive (debit) balance, credit-panel a
                # negative (credit) balance — determine roles by sign to be safe.
                if (d.debit - d.credit) >= 0:
                    debit_line, credit_line = d, c
                else:
                    debit_line, credit_line = c, d
                await Reconciliation.create(
                    debit_line=debit_line.id,
                    credit_line=credit_line.id,
                    amount=amt,
                    currency=currency_id,
                    exchange_rate=1.0,
                    date=today,
                )
                d_rem[d.id] -= amt
                c_rem[c.id] -= amt
                matched_total += amt
                affected_line_ids.add(d.id)
                affected_line_ids.add(c.id)

        if write_off_account_id:
            await self._write_off_remaining(
                debits, d_rem, write_off_account_id, write_off_label, currency_id, rounding, affected_line_ids
            )

        await self._refresh_documents(affected_line_ids)
        return {"matched": round_float(matched_total, rounding=rounding)}

    async def _write_off_remaining(
        self, debits, d_rem, write_off_account_id, write_off_label, currency_id, rounding, affected
    ):
        """Write off each debit line's leftover residual: a balanced entry moving
        the shortfall from the control account to the write-off account, then
        reconciled against the debit so the item closes."""
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        Reconciliation = get_model("Reconciliation")
        label = write_off_label or "Write-off"
        today = await company_today(self.company_id)

        for d in debits:
            leftover = round_float(d_rem.get(d.id, 0), rounding=rounding)
            if leftover <= 0:
                continue
            control_account = d.account
            journal = d.entry.journal if d.entry else None
            if not control_account or not journal:
                raise UserError("Cannot write off: source line has no control account or journal.")

            contact_id = d.contact.id if d.contact else None
            entry = await JournalEntry.create(
                date=today,
                journal=journal.id,
                state="Draft",
                reference=f"{label} - {(d.entry.reference or d.entry.number) if d.entry else ''}",
                currency=currency_id,
            )
            # Dr write-off account / Cr control account (clears the receivable residual).
            await JournalEntryLine.create(
                [
                    {
                        "entry": entry.id,
                        "account": write_off_account_id,
                        "debit": leftover,
                        "credit": 0.0,
                        "label": label,
                        "contact": contact_id,
                    },
                    {
                        "entry": entry.id,
                        "account": control_account.id,
                        "debit": 0.0,
                        "credit": leftover,
                        "label": label,
                        "contact": contact_id,
                    },
                ]
            )
            await entry.post()

            await entry.fetch_related("lines", "lines__account")
            wo_credit_line = next(l for l in entry.lines if l.account and l.account.id == control_account.id)
            await Reconciliation.create(
                debit_line=d.id,
                credit_line=wo_credit_line.id,
                amount=leftover,
                currency=currency_id,
                exchange_rate=1.0,
                date=today,
            )
            d_rem[d.id] = 0
            affected.add(d.id)
            affected.add(wo_credit_line.id)

    async def _refresh_documents(self, line_ids):
        """Recompute totals + payment status for any FinancialDocument whose entry
        owns one of the affected lines, so invoices flip to Paid/Partially Paid."""
        if not line_ids:
            return
        JournalEntryLine = get_model("JournalEntryLine")
        FinancialDocument = get_model("FinancialDocument")
        lines = await JournalEntryLine.filter(id__in=list(line_ids)).prefetch_related("entry").all()
        entry_ids = {l.entry.id for l in lines if l.entry}
        if not entry_ids:
            return
        docs = await FinancialDocument.filter(entry__in=list(entry_ids)).all()
        # The reconcile above is enough: `compute_totals` declares `entry__lines__amount_residual`
        # and `compute_payment_status` declares `total_due`, so the cascade recomputes and
        # persists both on its own. Recomputing by hand here dates from a time when that
        # chain stopped one model short; it does not any more.

    @Model.client_callable
    async def action_auto_match(self):
        """Reconcile all of the contact's open items against each other, oldest-first,
        within each control account. Leaves the net difference open (no write-off)."""
        if not self.contact_id:
            return {"matched": 0}
        data = await self.action_get_data()
        # Per control account: a receivable item and a payable item for the same contact
        # are two balances, and only items on one account settle each other.
        accounts = {d["account_id"] for d in data["debits"]} & {c["account_id"] for c in data["credits"]}
        matched = 0.0
        for account_id in sorted(accounts):
            result = await self.action_match(
                debit_line_ids=[d["id"] for d in data["debits"] if d["account_id"] == account_id],
                credit_line_ids=[c["id"] for c in data["credits"] if c["account_id"] == account_id],
            )
            matched += result["matched"]
        return {"matched": matched}
