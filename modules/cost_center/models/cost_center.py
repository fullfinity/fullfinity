from fullfinity.engine.base import *
from datetime import date


class CostCenter(Model):
    """A cost/profit center (project, department, …). Journal items can be tagged
    with one, and posting generates a cost entry per tagged line so the center
    accumulates a running balance (revenue positive, cost negative)."""

    _verbose_name = "Cost Center"
    _order_by = ["code ASC", "name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    code = Char(max_length=64, description="Reference")
    active = Boolean(default=True, description="Active")
    company = ManyToOne(
        "Company",
        related_name="cost_centers",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    currency = ManyToOne("Currency", related_name="cost_centers", on_delete="RESTRICT", description="Currency")
    entries = OneToMany("CostEntry", related_name="cost_center", description="Cost Entries")
    balance = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_balance",
        description="Balance",
    )

    @Model.calculate("entries", "entries__amount")
    async def compute_balance(self):
        await self.fetch_related("entries")
        self.balance = round(sum(e.amount or 0 for e in (self.entries or [])), 2)


class CostEntry(Model):
    _verbose_name = "Cost Entry"
    _order_by = ["date DESC", "id DESC"]

    cost_center = ManyToOne(
        "CostCenter",
        related_name="entries",
        required=True,
        on_delete="CASCADE",
        description="Cost Center",
    )
    name = Char(max_length=255, description="Description")
    date = Date(default=lambda self: date.today(), description="Date")
    amount = Monetary(
        default=0.0,
        description="Amount",
        hint="Positive = revenue (credit), negative = cost (debit).",
    )
    unit_amount = Float(default=0.0, description="Quantity")
    company = ManyToOne(
        "Company",
        related_name="cost_entries",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    currency = ManyToOne("Currency", related_name="cost_entries", on_delete="RESTRICT", description="Currency")
    ref = Char(max_length=255, description="Source")
    journal_entry_line = ManyToOne(
        "JournalEntryLine",
        related_name="cost_entries",
        on_delete="SET NULL",
        description="Journal Item",
    )


class JournalEntryLineCostCenter(Model):
    """Adds an optional cost center to journal items."""

    __inherit__ = "JournalEntryLine"

    cost_center = ManyToOne(
        "CostCenter",
        related_name="journal_entry_lines",
        on_delete="SET NULL",
        description="Cost Center",
    )


class JournalEntryCostCenter(Model):
    """On post, generate a cost entry for each journal line that carries a cost
    center (idempotent — re-posting won't duplicate)."""

    __inherit__ = "JournalEntry"

    async def post(self):
        result = await super().post()
        await self._generate_cost_entries()
        return result

    async def _generate_cost_entries(self):
        CostEntry = get_model("CostEntry")
        await self.fetch_related("lines")
        for line in self.lines or []:
            await line.fetch_related("cost_center")
            if not line.cost_center:
                continue
            existing = await CostEntry.filter(journal_entry_line=line.id).first()
            if existing:
                continue
            amount = round((line.credit or 0) - (line.debit or 0), 2)
            await CostEntry.create(
                cost_center=line.cost_center,
                name=line.label or self.number,
                date=self.date,
                amount=amount,
                company=self.company,
                currency=self.currency,
                ref=self.number,
                journal_entry_line=line,
            )
