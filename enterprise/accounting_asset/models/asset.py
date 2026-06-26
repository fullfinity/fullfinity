from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import date
from dateutil.relativedelta import relativedelta

# Safety cap on schedule length.
_MAX_DEPRECIATIONS = 600


class Asset(Model):
    """A fixed asset with a depreciation schedule.

    Confirming the asset builds a depreciation board (one line per period). Posting
    a line books a depreciation journal entry: Dr depreciation expense, Cr
    accumulated depreciation, reducing the asset's book value over its life.
    """

    _verbose_name = "Asset"
    _track = True
    _order_by = ["acquisition_date DESC", "name ASC"]

    name = Char(max_length=255, required=True, description="Asset Name")
    state = Selection(
        choices=["Draft", "Running", "Closed"],
        default="Draft",
        description="Status",
        clone=False,
    )
    acquisition_date = Date(
        required=True,
        default=lambda self: date.today(),
        description="Acquisition Date",
    )
    original_value = Monetary(
        required=True,
        default=0.0,
        currency_field="currency",
        description="Original Value",
        hint="Gross purchase value to depreciate.",
    )
    salvage_value = Monetary(
        default=0.0,
        currency_field="currency",
        description="Salvage Value",
        hint="Residual value not depreciated.",
    )

    method = Selection(
        choices=["Straight Line", "Declining"],
        default="Straight Line",
        description="Method",
    )
    method_number = Integer(
        default=5,
        required=True,
        description="Number of Depreciations",
        hint="How many periods the asset is depreciated over.",
    )
    method_period = Selection(
        choices=["Monthly", "Yearly"],
        default="Yearly",
        description="Period Length",
    )
    declining_factor = Float(
        default=2.0,
        description="Declining Factor",
        hint="Acceleration factor for the declining-balance method.",
    )

    company = ManyToOne(
        "Company",
        related_name="assets",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    currency = ManyToOne("Currency", related_name="assets", on_delete="RESTRICT", description="Currency")
    journal = ManyToOne(
        "Journal",
        related_name="assets",
        on_delete="RESTRICT",
        required=True,
        description="Depreciation Journal",
        hint="Miscellaneous journal for depreciation entries.",
    )
    asset_account = ManyToOne(
        "Account",
        related_name="assets_asset",
        on_delete="RESTRICT",
        description="Fixed Asset Account",
    )
    depreciation_account = ManyToOne(
        "Account",
        related_name="assets_depreciation",
        on_delete="RESTRICT",
        required=True,
        description="Accumulated Depreciation Account",
        hint="Credited as the asset depreciates.",
    )
    expense_account = ManyToOne(
        "Account",
        related_name="assets_expense",
        on_delete="RESTRICT",
        required=True,
        description="Depreciation Expense Account",
        hint="Debited each period.",
    )

    lines = OneToMany("AssetDepreciationLine", related_name="asset", description="Depreciation Board")

    depreciated_value = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_values",
        description="Depreciated Amount",
    )
    book_value = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_values",
        description="Book Value",
    )

    @Model.calculate("original_value", "lines", "lines__amount", "lines__state")
    async def compute_values(self):
        await self.fetch_related("lines")
        posted = sum((l.amount or 0) for l in (self.lines or []) if l.state == "Posted")
        self.depreciated_value = round(posted, 2)
        self.book_value = round((self.original_value or 0) - posted, 2)

    @Model.validate("method_number")
    def validate_method_number(self):
        if (self.method_number or 0) < 1:
            raise ValidationError("Number of depreciations must be at least 1.")

    async def action_confirm(self):
        """Build the depreciation board and move to Running."""
        if self.state != "Draft":
            raise UserError("Only draft assets can be confirmed.")
        await self._build_board()
        await self.update(state="Running")
        return await get_action(model="Asset", record_id=self.id)

    async def action_compute_depreciation(self):
        """Regenerate the board (Draft only — never touches posted lines)."""
        if self.state != "Draft":
            raise UserError("Recompute the board only while the asset is Draft.")
        await self._build_board()

    async def action_close(self):
        await self.update(state="Closed")

    async def _build_board(self):
        """Replace the (draft) board with a freshly computed schedule."""
        AssetDepreciationLine = get_model("AssetDepreciationLine")
        await self.fetch_related("lines")
        for line in self.lines or []:
            if line.state == "Posted":
                raise UserError("Cannot rebuild a board that already has posted depreciations.")
            await line.delete()

        depreciable = round((self.original_value or 0) - (self.salvage_value or 0), 2)
        n = min(self.method_number or 1, _MAX_DEPRECIATIONS)
        if depreciable <= 0 or n < 1:
            return

        step = relativedelta(months=1) if self.method_period == "Monthly" else relativedelta(years=1)

        amounts = self._schedule_amounts(depreciable, n)
        cumulative = 0.0
        line_date = self.acquisition_date
        for i, amount in enumerate(amounts):
            line_date = line_date + step
            cumulative = round(cumulative + amount, 2)
            await AssetDepreciationLine.create(
                asset=self,
                sequence=(i + 1) * 10,
                depreciation_date=line_date,
                amount=amount,
                cumulative_depreciation=cumulative,
                remaining_value=round((self.original_value or 0) - cumulative, 2),
                state="Draft",
            )

    def _schedule_amounts(self, depreciable, n):
        """Per-period amounts; the last absorbs rounding so the total is exact."""
        amounts = []
        if self.method == "Declining":
            rate = (self.declining_factor or 1.0) / n
            remaining = depreciable
            for i in range(n):
                if i == n - 1:
                    amounts.append(round(remaining, 2))
                else:
                    amt = round(remaining * rate, 2)
                    # Never depreciate below the straight-line floor for the rest.
                    straight_floor = round(remaining / (n - i), 2)
                    amt = max(amt, straight_floor) if amt < straight_floor else amt
                    amounts.append(amt)
                    remaining = round(remaining - amt, 2)
        else:  # Straight Line
            per = round(depreciable / n, 2)
            total = 0.0
            for i in range(n):
                if i == n - 1:
                    amounts.append(round(depreciable - total, 2))
                else:
                    amounts.append(per)
                    total = round(total + per, 2)
        return amounts

    async def action_post_depreciation(self):
        """Post every due (Draft, date ≤ today) depreciation line to the GL."""
        if self.state != "Running":
            raise UserError("Only running assets can post depreciation.")
        await self.fetch_related("lines")
        today = date.today()
        posted = 0
        for line in sorted(self.lines or [], key=lambda l: l.sequence or 0):
            if line.state == "Posted":
                continue
            ldate = line.depreciation_date
            if ldate and ldate <= today:
                await self._post_line(line)
                posted += 1
        # If the whole board is posted, the asset is fully depreciated.
        await self.fetch_related("lines")
        if self.lines and all(l.state == "Posted" for l in self.lines):
            await self.update(state="Closed")
        return {"type": "notification", "message": f"Posted {posted} depreciation(s)."}

    async def _post_line(self, line):
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        await self.fetch_related("journal", "expense_account", "depreciation_account", "currency")

        entry = await JournalEntry.create(
            journal=self.journal,
            date=line.depreciation_date,
            currency=self.currency,
        )
        label = f"Depreciation: {self.name}"
        await JournalEntryLine.create(
            entry=entry,
            account=self.expense_account,
            debit=line.amount,
            credit=0.0,
            label=label,
        )
        await JournalEntryLine.create(
            entry=entry,
            account=self.depreciation_account,
            debit=0.0,
            credit=line.amount,
            label=label,
        )
        await entry.post()
        await line.update(state="Posted", journal_entry=entry)


class AssetDepreciationLine(Model):
    _verbose_name = "Depreciation Line"
    _order_by = ["sequence ASC"]

    asset = ManyToOne(
        "Asset",
        related_name="lines",
        required=True,
        on_delete="CASCADE",
        description="Asset",
    )
    sequence = Integer(default=10, description="Sequence")
    depreciation_date = Date(description="Date")
    amount = Monetary(default=0.0, description="Depreciation")
    cumulative_depreciation = Monetary(default=0.0, description="Cumulative")
    remaining_value = Monetary(default=0.0, description="Book Value After")
    state = Selection(choices=["Draft", "Posted"], default="Draft", description="Status")
    journal_entry = ManyToOne(
        "JournalEntry",
        related_name="asset_depreciation_lines",
        on_delete="SET NULL",
        description="Journal Entry",
    )
