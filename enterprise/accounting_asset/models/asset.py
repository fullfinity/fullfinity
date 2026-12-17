# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.fields import field_label
from fullfinity.engine.utils import round_float
from dateutil.relativedelta import relativedelta

from fullfinity.engine.logging import setup_logger

logger = setup_logger()

# Safety cap on schedule length.
_MAX_DEPRECIATIONS = 600


class Asset(Model):
    """A fixed asset with a depreciation schedule.

    Confirming the asset builds a depreciation board (one line per period). Posting
    a line books a depreciation journal entry: Dr depreciation expense, Cr
    accumulated depreciation, reducing the asset's book value over its life.

    Disposing of it (scrapped, written off or sold) books the depreciation owed up to the
    disposal date, then takes the asset off the books: Dr accumulated depreciation, Dr the
    sale proceeds, Cr the asset at cost, and the difference to gain or loss on disposal.

    Amounts are held in the asset's currency and booked in the company's at the rate on the
    acquisition date: a fixed asset is a non-monetary item carried at historical cost, so its
    cost and every slice of depreciation out of it use that one rate (the accumulated
    depreciation then clears against the cost exactly at disposal). Only the sale proceeds —
    money actually received — convert at the disposal date.
    """

    _verbose_name = "Asset"
    _track = True
    _order_by = ["acquisition_date DESC", "name ASC"]

    # A closed (fully depreciated) asset is frozen; Running still allows schedule
    # tweaks on unposted lines. `action_close`/`action_post_depreciation` set the
    # Closed state as part of the transition, so `state` stays writable.
    _controlled_edits = [{
        "exclusions": ["state"],
        "condition": "Q(state__in=['Closed'])",
    }]
    _collaborate = True

    name = Char(max_length=255, required=True, description="Asset Name")
    state = Selection(
        choices=["Draft", "Running", "Closed"],
        default="Draft",
        description="Status",
        clone=False,
    )
    acquisition_date = Date(
        required=True,
        default=lambda self: company_today(),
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

    # Disposal — set before Dispose; frozen with the asset once it is closed.
    disposal_date = Date(
        description="Disposal Date",
        clone=False,
        hint="When the asset was sold, scrapped or written off. Leave blank to dispose of it today.",
    )
    sale_proceeds = Monetary(
        default=0.0,
        currency_field="currency",
        description="Sale Proceeds",
        clone=False,
        hint="What the buyer pays. Leave at zero for an asset scrapped or written off.",
    )
    proceeds_account = ManyToOne(
        "Account",
        related_name="assets_proceeds",
        on_delete="RESTRICT",
        description="Proceeds Account",
        hint="Debited with the sale proceeds. Leave blank to use the Outstanding Receipts account.",
        filter="Q(type__in=['Bank and Cash', 'Receivable', 'Current Assets'])",
    )
    buyer = ManyToOne(
        "Contact",
        related_name="assets_bought",
        on_delete="RESTRICT",
        description="Buyer",
        clone=False,
        hint="Who the asset is sold to. Needed when the proceeds go to a receivable account, "
        "so the buyer's payment can be told apart from other customers' payments.",
    )
    gain_loss_account = ManyToOne(
        "Account",
        related_name="assets_disposal_gain_loss",
        on_delete="RESTRICT",
        description="Gain/Loss Account",
        hint="Takes the difference between the proceeds and the book value. Leave blank to use the Gain/Loss on Asset Disposal account.",
        filter="Q(type__in=['Income', 'Other Income', 'Expense'])",
    )
    disposal_entry = ManyToOne(
        "JournalEntry",
        related_name="asset_disposals",
        on_delete="SET NULL",
        description="Disposal Entry",
        clone=False,
    )

    company = ManyToOne(
        "Company",
        related_name="assets",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
        required=True,
    )
    # Defaults to the company's own base currency — the amounts on this record are
    # held in it, and a blank leaves every Monetary here with no currency to render
    # or convert against. A caller that means another currency simply passes one.
    currency = ManyToOne(
        "Currency",
        related_name="assets",
        on_delete="RESTRICT",
        description="Currency",
        default=lambda self: get_user_company_currency(self),
    )
    journal = ManyToOne(
        "Journal",
        related_name="assets",
        on_delete="RESTRICT",
        required=True,
        description="Depreciation Journal",
        hint="Miscellaneous journal for depreciation entries.",
        filter="Q(type__eq='Miscellaneous')",
    )
    asset_account = ManyToOne(
        "Account",
        related_name="assets_asset",
        on_delete="RESTRICT",
        description="Fixed Asset Account",
        # The capitalised cost sits on the balance sheet.
        filter="Q(type__in=['Fixed Assets', 'Non-Current Assets'])",
    )
    depreciation_account = ManyToOne(
        "Account",
        related_name="assets_depreciation",
        on_delete="RESTRICT",
        required=True,
        description="Accumulated Depreciation Account",
        hint="Credited as the asset depreciates.",
        # A contra-asset: it nets against the asset account, so it lives with the assets.
        filter="Q(type__in=['Fixed Assets', 'Non-Current Assets'])",
    )
    expense_account = ManyToOne(
        "Account",
        related_name="assets_expense",
        on_delete="RESTRICT",
        required=True,
        description="Depreciation Expense Account",
        hint="Debited each period.",
        filter="Q(type__in=['Depreciation', 'Expense'])",
    )

    lines = OneToMany("AssetDepreciationLine", related_name="asset", description="Depreciation Board")

    async def _default_get(cls, context=None):
        # A new asset opens with its GL accounts pre-filled from their roles (editable).
        defaults = await super()._default_get(context)
        await get_model("AccountRole").apply_role_defaults(
            defaults,
            {
                "asset_account": "fixed_asset",
                "depreciation_account": "accumulated_depreciation",
                "expense_account": "depreciation_expense",
            },
        )
        # ...and the journal its depreciation entries post to, for the same reason.
        await get_model("Journal").apply_defaults(defaults, {"journal": "Miscellaneous"})
        return defaults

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

    @Model.calculate("original_value", "lines", "lines__amount", "lines__state", "currency")
    async def compute_values(self):
        await self.fetch_related("currency")
        for record in self:
            step = record._money_step()
            posted = sum(l.amount for l in (record.lines or []) if l.state == "Posted")
            record.depreciated_value = round_float(posted, rounding=step)
            record.book_value = round_float(record.original_value - posted, rounding=step)

    entry_count = Integer(
        default=0,
        store=False,
        calculate="compute_entry_count",
        description="Journal Entries",
    )

    @Model.calculate("lines", "lines__journal_entry", "disposal_entry")
    async def compute_entry_count(self):
        """The entries this asset produced — one per posted board line, plus the disposal
        entry — in ONE grouped query for the whole page."""
        records = [record for record in self]
        ids = [record.id for record in records if record.id]
        by_asset = {}
        if ids:
            rows = (
                await get_model("AssetDepreciationLine")
                .filter(Q(asset__in=ids), Q(journal_entry__isnull=False))
                .order_by()
                .annotate(entries=Count())
                .group_by("asset__id")
                .all()
            )
            by_asset = {row["asset__id"]: row.get("entries") or 0 for row in rows}
        for record in records:
            record.entry_count = by_asset.get(record.id, 0) + (1 if record.disposal_entry_id else 0)

    async def _entry_ids(self) -> list:
        """Every journal entry this asset produced: each posted board line's, then the
        disposal entry."""
        lines = await get_model("AssetDepreciationLine").filter(
            Q(asset=self.id), Q(journal_entry__isnull=False)
        ).all()
        ids = [line.journal_entry_id for line in lines]
        if self.disposal_entry_id:
            ids.append(self.disposal_entry_id)
        return ids

    async def action_view_journal_entries(self):
        """Open the journal entries this asset produced."""
        ids = await self._entry_ids()
        if not ids:
            raise UserError(t("This asset has no journal entries yet."))
        if len(ids) == 1:
            return await get_action(model="JournalEntry", record_id=ids[0])
        return await get_action(identifier="journal_entry_action", global_filter=f"Q(id__in={ids})")

    def _money_step(self):
        """The asset currency's rounding step — 0.001 for a dinar, 1 for a yen. The schedule
        is held in that currency, so it is rounded to it: rounding a dinar asset to cents
        depreciated a cost of 9,054.717 as 9,054.72 and left the asset below zero."""
        return (self.currency.rounding if self.currency else None) or 0.01

    @Model.validate("method_number")
    def validate_method_number(self):
        if (self.method_number) < 1:
            raise ValidationError("Number of depreciations must be at least 1.")

    @Model.validate("declining_factor")
    def validate_declining_factor(self):
        if self.declining_factor <= 0:
            raise ValidationError("The declining factor must be greater than zero.")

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
        """Close a fully depreciated asset that stays in use. An asset with depreciation
        still to post is not finished: post it, or dispose of the asset, which books what is
        owed and takes the asset off the books."""
        if self.state != "Running":
            raise UserError("Only running assets can be closed.")
        await self.fetch_related("lines")
        if any(line.state != "Posted" for line in self.lines or []):
            raise UserError(
                "This asset still has depreciation to post. Post it, or dispose of the asset instead."
            )
        await self.update(state="Closed")

    async def action_dispose(self):
        """Sell, scrap or write off the asset on its disposal date (today when blank).

        Posts the depreciation owed up to that date, drops the rest of the board (it will
        never run), then books the disposal: Dr accumulated depreciation, Dr the proceeds
        account with what the buyer pays, Cr the asset account at cost — and the difference
        between proceeds and book value to the gain/loss account."""
        if self.state != "Running":
            raise UserError("Only running assets can be disposed of.")
        disposal_date = self.disposal_date or await company_today(self.company_id)
        if disposal_date < self.acquisition_date:
            raise UserError("The disposal date can't be before the acquisition date.")
        if self.sale_proceeds < 0:
            raise UserError("Sale proceeds can't be negative.")
        await self.fetch_related("proceeds_account")
        if self.sale_proceeds and self.proceeds_account and self.proceeds_account.type == "Receivable" and not self.buyer_id:
            # Every customer's payments land on a trade receivable. With no buyer on the sale,
            # nothing tells the buyer's payment apart from theirs — on the books or on the cash
            # flow statement, which could then only find it through a match.
            raise UserError(t(
                "Set the {buyer} before selling to a receivable account: it says whose payment settles the sale.",
                buyer=field_label(self, "buyer"),
            ))

        Account = get_model("Account")
        # A system consequence of the authorized action, posted like depreciation (see
        # `_post_line`).
        with elevate():
            await self.fetch_related(
                "lines", "journal", "currency", "company", "company__currency",
                "asset_account", "depreciation_account", "proceeds_account", "gain_loss_account",
            )
            lines = sorted(self.lines or [], key=lambda l: l.sequence or 0)
            # Company amounts of the WHOLE board, read before its tail is dropped — the
            # board's last line is the one absorbing rounding.
            company_amounts = await self._company_amounts()
            for line in lines:
                if line.state != "Posted" and line.depreciation_date and line.depreciation_date <= disposal_date:
                    await self._post_line(line, company_amounts[line.id])
            await self.fetch_related("lines")
            posted = [l for l in (self.lines or []) if l.state == "Posted"]
            for line in self.lines or []:
                if line.state != "Posted":
                    await line.delete()

            rate, rounding = await self._booking_rate()
            company_currency = self.company.currency
            cost = round_float(self.original_value * rate, rounding=rounding)
            accumulated = round_float(sum(company_amounts[l.id] for l in posted), rounding=rounding)
            accumulated_record = round_float(sum(l.amount for l in posted), rounding=self._money_step())
            proceeds = 0.0
            if self.sale_proceeds:
                converted = await get_model("CurrencyRate").convert(
                    self.sale_proceeds, self.currency.id, company_currency.id, self.company_id, disposal_date
                )
                proceeds = round_float(converted, rounding=rounding)
            gain = round_float(proceeds + accumulated - cost, rounding=rounding)

            asset_account = self.asset_account or await Account.resolve_role(
                "fixed_asset", company_id=self.company_id, required=True
            )
            depreciation_account = self.depreciation_account or await Account.resolve_role(
                "accumulated_depreciation", company_id=self.company_id, required=True
            )
            label = t("Disposal: {name}", name=self.name)
            vals = []
            if accumulated:
                vals.append(dict(account=depreciation_account, debit=accumulated, credit=0.0,
                                 currency=self.currency, amount_currency=accumulated_record))
            if proceeds:
                proceeds_account = self.proceeds_account or await Account.resolve_role(
                    "outstanding_receipts", company_id=self.company_id, required=True
                )
                vals.append(dict(account=proceeds_account, debit=proceeds, credit=0.0,
                                 currency=self.currency, amount_currency=self.sale_proceeds,
                                 contact=self.buyer_id))
            if cost:
                vals.append(dict(account=asset_account, debit=0.0, credit=cost,
                                 currency=self.currency, amount_currency=-self.original_value))
            if gain:
                gain_loss_account = self.gain_loss_account or await Account.resolve_role(
                    "asset_disposal_gain_loss", company_id=self.company_id, required=True
                )
                # A gain is credited, a loss debited — always in the company's currency.
                vals.append(dict(account=gain_loss_account,
                                 debit=-gain if gain < 0 else 0.0, credit=gain if gain > 0 else 0.0,
                                 currency=company_currency, amount_currency=-gain))
            entry = None
            if vals:
                # The entry's Reference names its source, so searching Journal Entries for
                # the asset finds it.
                entry = await get_model("JournalEntry").create(
                    journal=self.journal, date=disposal_date, currency=self.currency, reference=label
                )
                JournalEntryLine = get_model("JournalEntryLine")
                for line_vals in vals:
                    await JournalEntryLine.create(entry=entry, label=label, **line_vals)
                await entry.post()
            await self.update(state="Closed", disposal_date=disposal_date, disposal_entry=entry)

        if gain > 0:
            message = t("Disposed of {name} with a gain of {amount}.", name=self.name, amount=gain)
        elif gain < 0:
            message = t("Disposed of {name} with a loss of {amount}.", name=self.name, amount=-gain)
        else:
            message = t("Disposed of {name} at book value.", name=self.name)
        return {"type": "notify", "message": message, "color": "green"}

    async def _build_board(self):
        """Replace the (draft) board with a freshly computed schedule."""
        AssetDepreciationLine = get_model("AssetDepreciationLine")
        await self.fetch_related("lines", "currency")
        for line in self.lines or []:
            if line.state == "Posted":
                raise UserError("Cannot rebuild a board that already has posted depreciations.")
            await line.delete()

        step_money = self._money_step()
        depreciable = round_float((self.original_value) - (self.salvage_value), rounding=step_money)
        n = min(self.method_number or 1, _MAX_DEPRECIATIONS)
        if depreciable <= 0 or n < 1:
            return

        step = relativedelta(months=1) if self.method_period == "Monthly" else relativedelta(years=1)

        amounts = self._schedule_amounts(depreciable, n, step_money)
        cumulative = 0.0
        for i, amount in enumerate(amounts):
            if not amount:
                # Fully depreciated early (an aggressive declining factor) — nothing is
                # left for the remaining periods.
                break
            # Counted from the acquisition date, never from the previous line: stepping a
            # month at a time from 31 January drifts to the 28th for good after February.
            line_date = self.acquisition_date + step * (i + 1)
            cumulative = round_float(cumulative + amount, rounding=step_money)
            await AssetDepreciationLine.create(
                asset=self,
                sequence=(i + 1) * 10,
                depreciation_date=line_date,
                amount=amount,
                cumulative_depreciation=cumulative,
                remaining_value=round_float((self.original_value) - cumulative, rounding=step_money),
                state="Draft",
            )

    def _schedule_amounts(self, depreciable, n, step=0.01):
        """Per-period amounts, rounded to the currency's `step`; the last absorbs rounding so
        the total is exact."""
        def r(value):
            return round_float(value, rounding=step)

        amounts = []
        if self.method == "Declining":
            rate = (self.declining_factor or 1.0) / n
            remaining = depreciable
            for i in range(n):
                if i == n - 1:
                    amounts.append(r(remaining))
                else:
                    amt = r(remaining * rate)
                    # Never depreciate below the straight-line floor for the rest.
                    straight_floor = r(remaining / (n - i))
                    amt = max(amt, straight_floor)
                    # ...nor beyond what is left: a factor above the number of periods
                    # (rate > 100%) would otherwise depreciate past zero and book a negative
                    # period to claw it back.
                    amt = min(amt, r(remaining))
                    amounts.append(amt)
                    remaining = r(remaining - amt)
        else:  # Straight Line
            per = r(depreciable / n)
            total = 0.0
            for i in range(n):
                if i == n - 1:
                    amounts.append(r(depreciable - total))
                else:
                    amounts.append(per)
                    total = r(total + per)
        return amounts

    async def action_post_depreciation(self):
        """Post every due (Draft, date ≤ today) depreciation line to the GL."""
        if self.state != "Running":
            raise UserError("Only running assets can post depreciation.")
        await self.fetch_related("lines")
        today = await company_today(self.company_id)
        posted = 0
        for line in sorted(self.lines or [], key=lambda l: l.sequence):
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
        return {"type": "notify", "message": t_plural("Posted {count} depreciation.",
                                     "Posted {count} depreciations.", count=posted)}

    async def cron_post_depreciation(cls):
        """Post every due depreciation line across all Running assets.

        The board is built at confirm time; this runs it — so a fixed asset (a rental fleet
        unit, a vehicle, a machine) depreciates each period on its own instead of waiting
        for someone to click Post Depreciation. Idempotent: posted lines are skipped, and
        only lines whose date has arrived are posted."""
        running = await cls.filter(state="Running").all()
        for asset_id in [asset.id for asset in running]:
            # Each asset under its own savepoint: one that fails part-way leaves no half-posted
            # depreciation behind, and does not take the rest of the run down with it.
            try:
                async with savepoint():
                    asset = await cls.filter(id=asset_id).first()
                    await asset.action_post_depreciation()
            except Exception:
                logger.exception("Depreciation posting failed for asset %s", asset_id)

    async def _booking_rate(self):
        """(rate, company rounding): one unit of the asset's currency in the company's, at
        the acquisition date — the historical rate a fixed asset is carried at."""
        await self.fetch_related("currency", "company", "company__currency")
        company_currency = self.company.currency
        rounding = (company_currency.rounding if company_currency else None) or 0.01
        if not self.currency or not company_currency or self.currency.id == company_currency.id:
            return 1.0, rounding
        rate = await get_model("CurrencyRate").convert(
            1.0, self.currency.id, company_currency.id, self.company_id, self.acquisition_date
        )
        return rate, rounding

    async def _company_amounts(self):
        """{line id: depreciation in the company's currency} for the whole board, each line
        converted at the booking rate and the last absorbing the rounding, so the board adds
        up to exactly the depreciable amount converted once."""
        await self.fetch_related("lines")
        rate, rounding = await self._booking_rate()
        lines = sorted(self.lines or [], key=lambda l: l.sequence or 0)
        total_company = round_float(sum(l.amount for l in lines) * rate, rounding=rounding)
        result = {}
        running = 0.0
        for i, line in enumerate(lines):
            if i == len(lines) - 1:
                result[line.id] = round_float(total_company - running, rounding=rounding)
            else:
                result[line.id] = round_float(line.amount * rate, rounding=rounding)
                running = round_float(running + result[line.id], rounding=rounding)
        return result

    async def _post_line(self, line, company_amount=None):
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        # Depreciation posting is a system consequence of the authorized "Post
        # Depreciation" action. Asset is manageable by invoicing_user, but the GL
        # (Journal/Account reads + JournalEntry/Line writes) is invoicing_admin-only —
        # so post to the ledger as a system op rather than granting asset users GL access.
        with elevate():
            await self.fetch_related("journal", "expense_account", "depreciation_account", "currency")

            Account = get_model("Account")
            expense_account = self.expense_account
            if not expense_account:
                expense_account = await Account.resolve_role("depreciation_expense", company_id=self.company_id, required=True)
            depreciation_account = self.depreciation_account
            if not depreciation_account:
                depreciation_account = await Account.resolve_role("accumulated_depreciation", company_id=self.company_id, required=True)
            if company_amount is None:
                company_amount = (await self._company_amounts())[line.id]

            label = t("Depreciation: {name}", name=self.name)
            # The entry's Reference names its source, so searching Journal Entries for the
            # asset finds its depreciation.
            entry = await JournalEntry.create(
                journal=self.journal,
                date=line.depreciation_date,
                currency=self.currency,
                reference=label,
            )
            await JournalEntryLine.create(
                entry=entry,
                account=expense_account,
                debit=company_amount,
                credit=0.0,
                label=label,
                currency=self.currency,
                amount_currency=line.amount,
            )
            await JournalEntryLine.create(
                entry=entry,
                account=depreciation_account,
                debit=0.0,
                credit=company_amount,
                label=label,
                currency=self.currency,
                amount_currency=-line.amount,
            )
            await entry.post()
            await line.update(state="Posted", journal_entry=entry)


class AssetDepreciationLine(Model):
    _verbose_name = "Depreciation Line"
    _order_by = ["sequence ASC"]

    # Once posted, the line has booked its depreciation journal entry — freeze it.
    # `_post_line` sets state/journal_entry (inside elevate()) as the Draft→Posted
    # transition, so those stay writable. Keyed on the line's own `state`, not the
    # parent asset's (the sync freeze evaluator can't traverse the relation).
    _controlled_edits = [{
        "exclusions": ["state", "journal_entry"],
        "condition": "Q(state__in=['Posted'])",
    }]

    asset = ManyToOne(
        "Asset",
        related_name="lines",
        required=True,
        on_delete="CASCADE",
        description="Asset",
        searchable=True,
    )
    sequence = Integer(default=10, description="Sequence")
    depreciation_date = Date(description="Date")
    amount = Monetary(default=0.0, description="Depreciation", currency_field="currency")
    cumulative_depreciation = Monetary(default=0.0, description="Cumulative", currency_field="currency")
    remaining_value = Monetary(default=0.0, description="Book Value After", currency_field="currency")
    # Currency the schedule amounts are in — the asset's.
    currency = ManyToOne(
        "Currency",
        related_name="asset_depreciation_lines_currency",
        description="Currency",
        related_field="asset__currency",
        store=False,
        on_delete="SET NULL",
    )
    state = Selection(choices=["Draft", "Posted"], default="Draft", description="Status")
    journal_entry = ManyToOne(
        "JournalEntry",
        related_name="asset_depreciation_lines",
        on_delete="SET NULL",
        description="Journal Entry",
    )

    async def get_display_name(self):
        # A schedule line has no name of its own — identify it by asset and date.
        for record in self:
            await record.fetch_related("asset")
            asset_name = record.asset.name if record.asset else ""
            date_str = readable_date(record.depreciation_date) if record.depreciation_date else ""
            record.display_name = " - ".join(p for p in (asset_name, date_str) if p) or str(record.id)
