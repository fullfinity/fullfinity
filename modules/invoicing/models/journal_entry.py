from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float


class JournalEntry(Model):
    _verbose_name = "Journal Entry"
    _name_field = "number"
    _track = True
    _controlled_edits = {"exclusions": ["state"], "condition": "Q(state__in=['Posted', 'Cancelled'])"}

    number = Char(max_length=50, description="Number", required=True, default="Draft")
    date = Date(
        description="Date",
        required=True,
    )
    journal = ManyToOne(
        "Journal",
        related_name="entries",
        required=True,
        description="Journal",
        on_delete="RESTRICT",
    )
    state = Selection(
        choices=["Draft", "Posted", "Cancelled"],
        description="State",
        default="Draft",
    )
    reference = Char(
        max_length=255,
        description="Reference",
    )
    narration = Text(
        description="Narration",
    )
    lines = OneToMany(
        "JournalEntryLine",
        related_name="entry",
        required=True,
        description="Lines",
    )
    company = ManyToOne(
        "Company",
        related_name="journal_entries",
        description="Company",
        related_field="journal__company",
        on_delete="CASCADE",
    )
    currency = ManyToOne(
        "Currency",
        related_name="journal_entries",
        description="Currency",
        on_delete="SET NULL",
    )
    company_currency = ManyToOne(
        "Currency",
        related_name="company_currency_journal_entries",
        description="Company Currency",
        related_field="company__currency",
        on_delete="SET NULL",
    )
    # Totals are in COMPANY CURRENCY (same as journal entry lines debit/credit)
    total_debit = Monetary(
        description="Total Debit",
        default=0.0,
        calculate="get_totals",
        store=False,
        currency_field="company_currency",
        hint="Sum of all debit amounts in company currency",
    )
    total_credit = Monetary(
        description="Total Credit",
        default=0.0,
        calculate="get_totals",
        store=False,
        currency_field="company_currency",
        hint="Sum of all credit amounts in company currency",
    )
    total_amount = Monetary(
        description="Total Amount",
        default=0.0,
        calculate="get_totals",
        store=False,
        currency_field="company_currency",
        hint="Absolute value of total debit",
    )

    async def name_search(cls, term=None, limit=5, filters=None, operator="icontains"):
        if term:
            search_q = Q(number__icontains=term)
            filters = (filters & search_q) if filters else search_q
            return await super().name_search(limit=limit, filters=filters)
        return await super().name_search(term=term, limit=limit, filters=filters)

    async def get_display_name(self) -> str:
        self.display_name = self.number

    @Model.ui_effect("journal")
    async def set_currency(self):
        await self.fetch_related("journal", "journal__currency", "journal__company", "journal__company__currency")
        if self.journal:
            if self.journal.currency:
                self.currency = self.journal.currency
            elif self.journal.company and self.journal.company.currency:
                self.currency = self.journal.company.currency

    @Model.calculate("lines", "lines__debit", "lines__credit")
    async def get_totals(self):
        await self.fetch_related("lines")
        lines = self.lines or []
        self.total_debit = sum(line.debit or 0 for line in lines)
        self.total_credit = sum(line.credit or 0 for line in lines)
        self.total_amount = abs(self.total_debit)

    async def post(self):
        """
        Post the journal entry, ensuring it is balanced and has valid lines.
        """
        await self.fetch_related("lines")
        if not self.lines or len(self.lines) < 2:
            raise UserError("A journal entry must have at least 2 lines to be posted")
        if not self.number or self.number == "Draft":
            await self.generate_sequence()
        await self.is_balanced()
        self.state = "Posted"
        # Use with_ctx to allow the state change during posting
        await self.with_ctx(posting=True).save()

    async def generate_sequence(self):
        await self.fetch_related("journal", "journal__numbering_sequence")
        if not self.journal:
            raise UserError("A journal entry cannot be posted without a journal. Select a journal to post the entry.")
        sequence = self.journal.numbering_sequence
        if not sequence:
            raise UserError(f"The journal '{self.journal.name}' has no numbering sequence configured.")
        with elevate():
            self.number = await sequence.generate_sequence(date=self.date)

    async def update(cls, records, **vals):
        # Prevent modification of posted entries (except state changes for cancellation)
        # Allow updates during posting process (via with_ctx(posting=True))
        for record in records:
            if record.state == "Posted" and not record._ctx.get("posting"):
                allowed_fields = {"state"}
                if not set(vals.keys()).issubset(allowed_fields):
                    raise UserError("Posted journal entries cannot be modified. Cancel the entry first.")

        result = await super().update(records, **vals)

        # Validate balance after update (skip for posted entries)
        for record in records:
            if record.state != "Posted":
                await record.is_balanced()

        return result

    async def create(cls, records):
        result = await super().create(records)

        # Validate balance for each created entry
        for instance in result:
            await instance.is_balanced()

        return result

    async def cancel(self):
        """
        Cancel the journal entry.
        """
        if self.state == "Cancelled":
            raise UserError("Journal entry is already cancelled")
        self.state = "Cancelled"
        await self.save()

    async def reset_to_draft(self):
        """
        Reset a cancelled journal entry back to draft.
        """
        if self.state != "Cancelled":
            raise UserError("Only cancelled journal entries can be reset to draft")
        self.state = "Draft"
        await self.save()

    async def is_balanced(self) -> bool:
        """
        Check if the journal entry is balanced (total debit equals total credit).
        debit/credit are in COMPANY CURRENCY, so use company_currency rounding.
        """
        await self.fetch_related("lines", "company_currency")
        # Use company currency rounding since debit/credit are in company currency
        rounding = self.company_currency.rounding if self.company_currency and self.company_currency.rounding else 0.01

        # Sum all debits and credits (in company currency)
        # Round the sums to avoid floating point precision errors from addition
        total_debit = round_float(sum(line.debit or 0 for line in self.lines), rounding=rounding)
        total_credit = round_float(sum(line.credit or 0 for line in self.lines), rounding=rounding)

        # Check balance - after rounding, difference should be exactly 0 or 1 penny
        difference = abs(total_debit - total_credit)

        if difference > rounding:
            raise UserError(
                f"A journal entry's debit and credit must be balanced. "
                f"Debit: {total_debit}, Credit: {total_credit}, Difference: {difference}"
            )

        return True
