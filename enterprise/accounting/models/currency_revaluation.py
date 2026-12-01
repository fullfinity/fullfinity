# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from fullfinity.engine.utils import round_float, is_zero
from datetime import timedelta


class CurrencyRevaluation(Model):
    """Period-end revaluation of open foreign-currency balances.

    For each (account, foreign currency) it compares the book value (company
    currency, at historical rates) against the foreign balance × the current rate,
    and posts the unrealized gain/loss difference — plus a reversal dated the next
    day, so re-running later recomputes from scratch (no double counting).
    """

    _verbose_name = "Currency Revaluation"
    _order_by = ["date DESC", "id DESC"]

    # Once posted, the revaluation and its reversal entries are booked to the GL —
    # freeze the record. `action_revalue` sets state/entry links as part of the
    # Draft→Posted transition, so those stay writable (name/note are readonly).
    _controlled_edits = [{
        "exclusions": ["state", "revaluation_entry", "reversal_entry"],
        "condition": "Q(state__in=['Posted'])",
    }]

    name = Char(max_length=64, default="Draft", readonly=True, clone=False, description="Reference")
    date = Date(required=True, default=lambda self: company_today(), description="Revaluation Date")
    company = ManyToOne(
        "Company",
        related_name="currency_revaluations",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
        required=True,
    )
    journal = ManyToOne(
        "Journal",
        related_name="currency_revaluations",
        required=True,
        on_delete="RESTRICT",
        description="Journal",
        hint="Miscellaneous journal for the revaluation entries.",
        filter="Q(type__eq='Miscellaneous')",
    )
    state = Selection(choices=["Draft", "Posted"], default="Draft", clone=False, description="Status")
    revaluation_entry = ManyToOne(
        "JournalEntry",
        related_name="revaluation_of",
        on_delete="SET NULL",
        description="Revaluation Entry",
    )
    reversal_entry = ManyToOne(
        "JournalEntry",
        related_name="revaluation_reversal_of",
        on_delete="SET NULL",
        description="Reversal Entry",
    )
    note = Text(readonly=True, description="Result")


    async def action_revalue(self):
        if self.state != "Draft":
            raise UserError("This revaluation has already been posted.")

        await self.fetch_related("company", "company__currency", "journal")
        company = self.company
        company_currency_id = company.currency.id if company.currency else None

        adjustments = await self._compute_adjustments(company, company_currency_id)
        if not adjustments:
            await self.update(
                state="Posted",
                name=self._reference(),
                note="No revaluation needed — all balances already at the current rate.",
            )
            return {"type": "notify", "message": "Nothing to revalue."}

        gain_account, loss_account = await self._gain_loss_accounts()
        entry = await self._post(adjustments, gain_account, loss_account, reverse=False, on=self.date)
        reversal = await self._post(
            adjustments, gain_account, loss_account, reverse=True, on=self.date + timedelta(days=1)
        )

        await self.update(
            state="Posted",
            name=self._reference(),
            revaluation_entry=entry,
            reversal_entry=reversal,
            # No date in the note: the revaluation's own `date` field shows it per reader.
            note=t_plural(
                "Revalued {count} balance.", "Revalued {count} balances.", count=len(adjustments)
            ),
        )
        return await get_action(model="CurrencyRevaluation", record_id=self.id)

    async def _compute_adjustments(self, company, company_currency_id):
        """Returns [(account, contact_id, diff)] — company-currency adjustment per
        (account, currency, and — on a receivable/payable — contact) needed to bring book
        value to foreign balance × the rate on the revaluation date."""
        JournalEntryLine = get_model("JournalEntryLine")
        CurrencyRate = get_model("CurrencyRate")

        # Only what was on the books ON the revaluation date. Without the date bound a
        # back-dated revaluation revalued balances that did not exist yet — later
        # invoices, later payments — at a rate that predates them.
        lines = (
            await JournalEntryLine.filter(
                Q(entry__state="Posted")
                & Q(entry__journal__company__id=company.id)
                & Q(currency__isnotnull=True)
                & Q(entry__date__lte=self.date)
            )
            .prefetch_related("account", "currency")
            .all()
        )
        rounding = company.currency.rounding if company.currency else 0.01

        # Only monetary balance-sheet accounts are revalued; P&L accounts stay at
        # their transaction-date rate.
        monetary_types = {"Receivable", "Payable", "Bank and Cash", "Credit Card"}

        # Money is held in the currency of the account it sits in. A receivable or payable
        # is owed in the document's currency, so its foreign balance is an exposure. A bank,
        # cash or card account holds the currency of its JOURNAL: a dollar receipt banked
        # into a euro account carries its dollar amount on the line (what was paid), but
        # the account holds euros — nothing in it moves with the dollar. Revaluing it posted
        # an unrealized gain or loss every month end on money that has no exposure, and
        # stated the bank above or below what the bank holds. So a foreign balance on one
        # of these is revalued only where a journal of this company keeps that account in
        # that currency.
        held_in = {
            (journal.default_account_id, journal.currency_id)
            for journal in await get_model("Journal").filter(company=company.id).all()
            if journal.default_account_id and journal.currency_id
            and journal.currency_id != company_currency_id
        }

        groups = {}
        for line in lines:
            if not line.account or not line.currency:
                continue
            if company_currency_id and line.currency.id == company_currency_id:
                continue
            if line.account.type not in monetary_types:
                continue
            if (
                line.account.type not in ("Receivable", "Payable")
                and (line.account.id, line.currency.id) not in held_in
            ):
                continue
            # A receivable/payable is revalued PER CONTACT: its adjustment belongs to
            # someone's balance, and the aged and partner ledgers read it by contact. A
            # contact-less adjustment on a control account sits in no one's account.
            contact_id = line.contact_id if line.account.type in ("Receivable", "Payable") else None
            key = (line.account.id, line.currency.id, contact_id)
            g = groups.setdefault(
                key,
                {
                    "account": line.account,
                    "currency": line.currency,
                    "contact": contact_id,
                    "foreign": 0.0,
                    "book": 0.0,
                },
            )
            g["foreign"] += line.amount_currency
            g["book"] += line.debit - line.credit

        adjustments = []
        for g in groups.values():
            # Revaluing at a guessed parity rate reports a gain or loss that did not happen.
            rate = await CurrencyRate.get_rate(
                g["currency"].id, company.id, self.date, required=True
            )
            # The company currency's own precision — not two decimals, which is wrong for
            # every currency that does not have exactly two.
            current_value = round_float(g["foreign"] * rate, rounding=rounding)
            diff = round_float(current_value - g["book"], rounding=rounding)
            if not is_zero(diff, rounding=rounding):
                adjustments.append((g["account"], g["contact"], diff))
        return adjustments

    async def _gain_loss_accounts(self):
        Account = get_model("Account")
        gain = await Account.resolve_role(
            "currency_exchange_gain", company_id=self.company.id, required=True
        )
        loss = await Account.resolve_role(
            "currency_exchange_loss", company_id=self.company.id, required=True
        )
        return gain, loss

    def _reference(self):
        """A REFERENCE, like a document number: ISO on purpose — it sorts, and reads the same
        to everyone. Not prose."""
        return f"REVAL-{self.date}"

    async def _post(self, adjustments, gain_account, loss_account, reverse, on):
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")

        entry = await JournalEntry.create(
            journal=self.journal,
            date=on,
            currency=self.company.currency,
            state="Draft",
            unrealized_revaluation=True,
            # The revaluation's own reference, so the entry and its reversal are found by it.
            reference=self._reference() + (" (reversal)" if reverse else ""),
        )
        label = "Currency revaluation" + (" (reversal)" if reverse else "")
        for account, contact_id, diff in adjustments:
            # Counterpart is fixed by the ORIGINAL diff (gain if the balance rose,
            # loss if it fell) so the reversal hits the same account with swapped
            # sides — not a different gain/loss account.
            counterpart = gain_account if diff > 0 else loss_account
            d = -diff if reverse else diff
            await JournalEntryLine.create(
                entry=entry,
                account=account,
                debit=d if d > 0 else 0.0,
                credit=-d if d < 0 else 0.0,
                label=label,
                contact=contact_id,
            )
            await JournalEntryLine.create(
                entry=entry,
                account=counterpart,
                debit=-d if d < 0 else 0.0,
                credit=d if d > 0 else 0.0,
                label=label,
            )
        await entry.post()
        return entry

    async def _default_get(cls, context=None):
        # Open with the journal this would have posted to (editable) rather than a
        # required blank — `Journal.resolve_default` already knows the answer.
        defaults = await super()._default_get(context)
        await get_model("Journal").apply_defaults(defaults, {"journal": "Miscellaneous"})
        return defaults
