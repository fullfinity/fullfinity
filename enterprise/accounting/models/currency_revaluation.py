from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from datetime import date, timedelta


class CurrencyRevaluation(Model):
    """Period-end revaluation of open foreign-currency balances.

    For each (account, foreign currency) it compares the book value (company
    currency, at historical rates) against the foreign balance × the current rate,
    and posts the unrealized gain/loss difference — plus a reversal dated the next
    day, so re-running later recomputes from scratch (no double counting).
    """

    _verbose_name = "Currency Revaluation"
    _order_by = ["date DESC", "id DESC"]

    name = Char(max_length=64, default="Draft", readonly=True, clone=False, description="Reference")
    date = Date(required=True, default=lambda self: date.today(), description="Revaluation Date")
    company = ManyToOne(
        "Company",
        related_name="currency_revaluations",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    journal = ManyToOne(
        "Journal",
        related_name="currency_revaluations",
        required=True,
        on_delete="RESTRICT",
        description="Journal",
        hint="Miscellaneous journal for the revaluation entries.",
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
                name=f"REVAL/{self.date}",
                note="No revaluation needed — all balances already at the current rate.",
            )
            return {"type": "notification", "message": "Nothing to revalue."}

        gain_account, loss_account = await self._gain_loss_accounts()
        entry = await self._post(adjustments, gain_account, loss_account, reverse=False, on=self.date)
        reversal = await self._post(
            adjustments, gain_account, loss_account, reverse=True, on=self.date + timedelta(days=1)
        )

        await self.update(
            state="Posted",
            name=f"REVAL/{self.date}",
            revaluation_entry=entry,
            reversal_entry=reversal,
            note=f"Revalued {len(adjustments)} balance(s) as of {self.date}.",
        )
        return await get_action(model="CurrencyRevaluation", record_id=self.id)

    async def _compute_adjustments(self, company, company_currency_id):
        """Returns [(account, diff)] — company-currency adjustment per (account,
        currency) needed to bring book value to foreign balance × current rate."""
        JournalEntryLine = get_model("JournalEntryLine")
        CurrencyRate = get_model("CurrencyRate")

        lines = (
            await JournalEntryLine.filter(
                Q(entry__state="Posted") & Q(entry__journal__company__id=company.id) & Q(currency__isnotnull=True)
            )
            .prefetch_related("account", "currency")
            .all()
        )

        # Only monetary balance-sheet accounts are revalued; P&L accounts stay at
        # their transaction-date rate.
        monetary_types = {"Receivable", "Payable", "Bank and Cash", "Credit Card"}

        groups = {}
        for line in lines:
            if not line.account or not line.currency:
                continue
            if company_currency_id and line.currency.id == company_currency_id:
                continue
            if line.account.type not in monetary_types:
                continue
            key = (line.account.id, line.currency.id)
            g = groups.setdefault(
                key, {"account": line.account, "currency": line.currency, "foreign": 0.0, "book": 0.0}
            )
            g["foreign"] += line.amount_currency or 0.0
            g["book"] += (line.debit or 0.0) - (line.credit or 0.0)

        adjustments = []
        for g in groups.values():
            rate = await CurrencyRate.get_rate(g["currency"].id, company.id, self.date)
            current_value = round(g["foreign"] * rate, 2)
            diff = round(current_value - g["book"], 2)
            if abs(diff) >= 0.01:
                adjustments.append((g["account"], diff))
        return adjustments

    async def _gain_loss_accounts(self):
        Account = get_model("Account")
        gid = await get_app_config("exchange_gain_account", self.company.id)
        gain = (await Account.filter(id=gid).first()) if gid else None
        if not gain:
            gain = await Account.filter(identifier="currency_exchange_gain").first()
        lid = await get_app_config("exchange_loss_account", self.company.id)
        loss = (await Account.filter(id=lid).first()) if lid else None
        if not loss:
            loss = await Account.filter(identifier="currency_exchange_loss").first()
        if not gain or not loss:
            raise UserError("Configure exchange gain/loss accounts in the Invoicing settings first.")
        return gain, loss

    async def _post(self, adjustments, gain_account, loss_account, reverse, on):
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")

        entry = await JournalEntry.create(
            journal=self.journal,
            date=on,
            currency=self.company.currency,
            state="Draft",
        )
        label = "Currency revaluation" + (" (reversal)" if reverse else "")
        for account, diff in adjustments:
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
