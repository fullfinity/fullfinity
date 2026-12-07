# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.utils import money_is_zero, round_float
import calendar
from datetime import date, timedelta
from dateutil.relativedelta import relativedelta

from fullfinity.engine.logging import setup_logger

logger = setup_logger()

# Safety cap on schedule length.
_MAX_PERIODS = 600


class DeferredEntry(Model):
    """A deferred revenue or expense spread across future periods.

    Confirming builds a recognition schedule (one line per period, straight-line).
    Posting a due line books a recognition journal entry that moves one slice from the
    balance-sheet deferral account into the income/expense account:

      - Revenue: Dr Deferred Revenue (liability ↓)  Cr Income (↑)
      - Expense: Dr Expense (↑)                      Cr Prepaid/Deferred Expense (asset ↓)

    Generated from a posted invoice or bill (``source_document``), the document has
    already booked the whole net into income/expense, so confirming first RECLASSIFIES it
    into the deferral account (Revenue: Dr Income / Cr Deferred Revenue; Expense: Dr
    Prepaid / Cr Expense) — otherwise recognition would book the same income a second time.
    A credit or debit note defers a NEGATIVE amount: every entry it produces is the
    mirror image of the invoice's, so the refund stays a refund.

    Amounts are held in the entry's currency and booked in the company's at ONE rate — the
    source document's own, else the rate on the start date. A deferral is a non-monetary
    balance (revenue received in advance, a prepaid cost): it is carried at the rate of the
    transaction that created it and is never revalued, so the slices recognized out of it
    must use that same rate, or the deferral account would never come back to zero.

    Two ways to spread it. "Monthly"/"Yearly" split the amount evenly over a number of
    periods counted from the start date. "By Day" spreads it over the DAYS of a term (start
    to end date, both inclusive) — straight-line in time, which is what a term that does not
    line up with calendar months needs (a lease, a rental, a service period): each calendar
    month's share is recognized at that month's end, the last at the end of the term.

    If the source document is cancelled, the deferral is cancelled with it: its
    reclassification and every recognition it posted are cancelled, so the books are back
    where the cancelled document left them.

    Mirrors the fixed-asset depreciation board — same build/post lifecycle, opposite
    balance-sheet side.
    """

    _verbose_name = "Deferred Entry"
    _track = True
    _order_by = ["start_date DESC", "name ASC"]

    # Confirming posts the reclassification and fixes the schedule against it, so from Running
    # on the amounts, accounts, journal, currency and dates are what the books already say:
    # changing one afterwards stranded a balance in the deferral account (the reclassification
    # moved one amount, recognition took back another). Only the description stays editable.
    # Every write on a running entry is the system's: `action_recognize`/`action_close` set
    # Closed (`state`), `cancel_with_source` sets Cancelled and the reclassification migration
    # sets `reclass_entry` — the last two elevated. The schedule lines carry their own rule,
    # keyed on this entry's state (see DeferredRecognitionLine).
    _controlled_edits = [
        {
            "id": "deferral_running",
            "rows": True,
            "exclusions": ["state", "name"],
            "condition": "Q(state='Running')",
            "message": "This deferral is running: its amounts, accounts and schedule are already in the books. Close it to recognize the rest now.",
        },
        {
            "id": "deferral_finished",
            "rows": True,
            "exclusions": ["state"],
            "condition": "Q(state__in=['Closed', 'Cancelled'])",
        },
    ]
    _collaborate = True

    name = Char(max_length=255, required=True, description="Description")
    deferral_type = Selection(
        choices=["Revenue", "Expense"],
        default="Revenue",
        required=True,
        description="Type",
        clone=False,
        hint="Revenue defers income you've invoiced; Expense defers a prepaid cost.",
    )
    state = Selection(
        choices=["Draft", "Running", "Closed", "Cancelled"],
        default="Draft",
        description="Status",
        clone=False,
    )
    start_date = Date(
        required=True,
        default=lambda self: company_today(),
        description="Start Date",
        hint="The first period is recognized on this date. Spread By Day, the first day of the term.",
    )
    end_date = Date(
        description="End Date",
        hint="The last day of the term (inclusive) the amount is spread over, day by day.",
    )
    total_amount = Monetary(
        required=True,
        default=0.0,
        currency_field="currency",
        description="Amount to Defer",
        hint="Net amount spread across the recognition periods. Negative for a credit or debit note, which reverses a deferral.",
    )
    method_number = Integer(
        default=12,
        required=True,
        description="Number of Periods",
        hint="How many periods the amount is recognized over.",
    )
    method_period = Selection(
        choices=["Monthly", "Yearly", "By Day"],
        default="Monthly",
        description="Period Length",
        hint="Monthly and Yearly split the amount evenly over the number of periods. By Day "
        "spreads it over the days from the start to the end date and recognizes each "
        "month's share at its month end.",
    )

    company = ManyToOne(
        "Company",
        related_name="deferred_entries",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
        required=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="deferred_entries",
        on_delete="RESTRICT",
        default=lambda self: get_user_company_currency(self),
        description="Currency",
    )
    # Required and picked on the form (Miscellaneous-filtered), or set by the caller that
    # generates the entry — same as the asset depreciation journal.
    journal = ManyToOne(
        "Journal",
        related_name="deferred_entries",
        on_delete="RESTRICT",
        required=True,
        description="Journal",
        hint="Miscellaneous journal the recognition entries post to.",
        filter="Q(type__eq='Miscellaneous')",
    )

    # Balance-sheet holding account. Blank → resolved from the deferred-revenue /
    # deferred-expense role at post time (an override, never a required-but-empty landmine).
    deferred_account = ManyToOne(
        "Account",
        related_name="deferred_balance",
        on_delete="RESTRICT",
        description="Deferral Account",
        hint="Leave blank to use the deferred-revenue (liability) or prepaid-expense (asset) role.",
        # Deferred revenue is a liability, a prepaid expense an asset — a deferral is held
        # on one side or the other of the balance sheet, never in P&L.
        filter="Q(type__in=['Current Liability', 'Non-Current Liability', 'Current Assets', 'Non-Current Assets', 'Prepayments'])",
    )
    # Income/expense account recognized into. Blank → default income / default expense role.
    recognition_account = ManyToOne(
        "Account",
        related_name="deferred_recognition",
        on_delete="RESTRICT",
        description="Recognition Account",
        hint="Leave blank to use the default income (revenue) or default expense role.",
        # Recognition moves the deferral into P&L.
        filter="Q(type__in=['Income', 'Other Income', 'Expense', 'Cost of Revenue', 'Depreciation', 'Finance Cost'])",
    )

    source_document = ManyToOne(
        "FinancialDocument",
        related_name="deferred_entries",
        on_delete="SET NULL",
        description="Source",
        hint="The invoice or bill this deferral was generated from, if any.",
    )

    # The entry that moved a source document's net out of income/expense into the deferral
    # account, posted when the entry is confirmed.
    reclass_entry = ManyToOne(
        "JournalEntry",
        related_name="deferred_reclassifications",
        on_delete="SET NULL",
        description="Reclassification Entry",
        clone=False,
    )

    lines = OneToMany("DeferredRecognitionLine", related_name="deferred", description="Recognition Schedule")

    recognized_amount = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_values",
        description="Recognized",
    )
    deferred_balance = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_values",
        description="Remaining Deferred",
    )

    @Model.calculate("total_amount", "state", "lines", "lines__amount", "lines__state", "currency")
    async def compute_values(self):
        await self.fetch_related("currency")
        for record in self:
            step = record._money_step()
            if record.state == "Cancelled":
                # Everything it booked was cancelled with its source document.
                record.recognized_amount = 0.0
                record.deferred_balance = 0.0
                continue
            posted = sum(l.amount for l in (record.lines or []) if l.state == "Posted")
            record.recognized_amount = round_float(posted, rounding=step)
            record.deferred_balance = round_float(record.total_amount - posted, rounding=step)

    def _money_step(self):
        """The entry currency's rounding step — 0.001 for a dinar, 1 for a yen. The schedule
        is held in that currency: rounded to cents, a dinar deferral of 1,234.567 recognised
        1,234.57 and left the deferral account 0.003 short for good."""
        return (self.currency.rounding if self.currency else None) or 0.01

    @Model.validate("method_number")
    def validate_method_number(self):
        if (self.method_number) < 1:
            raise ValidationError("Number of periods must be at least 1.")

    async def action_confirm(self):
        """Build the recognition schedule and move to Running. An entry generated from a
        posted document first moves that document's net into the deferral account."""
        if self.state != "Draft":
            raise UserError("Only draft entries can be confirmed.")
        if self.source_document_id:
            await self._check_source_document()
        await self._build_board()
        if self.source_document_id:
            await self._post_reclassification()
        await self.update(state="Running")
        return await get_action(model="DeferredEntry", record_id=self.id)

    async def _check_source_document(self):
        """Refuse to defer more of a document than it booked — the guard that makes a
        second deferral of the same invoice impossible, however it was created (a second
        Defer, a duplicated entry, one typed by hand)."""
        await self.fetch_related("source_document")
        document = self.source_document
        if document.state != "Posted":
            raise UserError("Post the document before deferring it.")
        if document.currency_id != self.currency_id:
            raise UserError("A deferral of a document must be in the document's currency.")
        # The reclassification mirrors the side the document posted on, so the type follows
        # the document: what a customer document booked was revenue, a vendor's expense.
        if (self.deferral_type == "Revenue") != (document.type in ("Customer Invoice", "Credit Note")):
            raise UserError("A customer document defers revenue, and a vendor document defers expense.")
        recognition_account = await self._recognition_account()
        nets = await document.deferrable_by_account()
        if recognition_account.id not in nets:
            raise UserError(
                t(
                    "{document} posted nothing to {account}, so there is nothing there to defer.",
                    document=document.number or document.type,
                    account=recognition_account.display_name,
                )
            )
        available = nets[recognition_account.id][1]
        others = await get_model("DeferredEntry").filter(
            Q(source_document=document.id) & Q(state__in=["Running", "Closed"]) & ~Q(id=self.id)
        ).all()
        claimed = 0.0
        for other in others:
            if (await other._recognition_account()).id == recognition_account.id:
                claimed += other.total_amount
        await self.fetch_related("currency")
        over = abs(claimed + self.total_amount) - abs(available)
        if self.total_amount * available < 0 or (over > 0 and not money_is_zero(over, self.currency)):
            raise UserError(
                t(
                    "{document} has already been deferred. Only {available} was booked to {account}.",
                    document=document.number or document.type,
                    available=format_monetary(available, self.currency, locale=await ambient_number_locale()),
                    account=recognition_account.display_name,
                )
            )

    async def _post_reclassification(self, on_date=None):
        """Move the source document's net from income/expense into the deferral account, on
        the document's date (or `on_date`): the document booked it in full, and recognition
        will bring it back slice by slice."""
        with elevate():
            await self.fetch_related("source_document", "journal", "currency")
            deferred_account, recognition_account = await self._accounts()
            if self.deferral_type == "Revenue":
                debit_account, credit_account = recognition_account, deferred_account
            else:
                debit_account, credit_account = deferred_account, recognition_account
            entry = await self._book(
                await self._open_date(on_date or self.source_document.date),
                debit_account,
                credit_account,
                self.total_amount,
                await self._company_total(),
                t("Deferral: {name}", name=self.name),
            )
            await self.update(reclass_entry=entry)

    async def _open_date(self, on_date):
        """`on_date`, or the first day after the company's lock date when `on_date` is in a
        period the books have closed. A recognition or reclassification is owed whether or not
        its period is still open, and a closed period is never changed — so it lands on the
        first open day instead. Refusing it stopped the deferral for good: the line stayed due,
        every later line waited behind it, and the scheduled run failed on it every day."""
        locked = await get_model("JournalEntry").locked_through(self.company_id)
        if locked and on_date <= locked:
            return locked + timedelta(days=1)
        return on_date

    async def action_compute_schedule(self):
        """Regenerate the schedule (Draft only — never touches posted lines)."""
        if self.state != "Draft":
            raise UserError("Recompute the schedule only while the entry is Draft.")
        await self._build_board()

    async def action_close(self):
        """End the deferral now: whatever is still deferred is recognized today, in one entry,
        and the entry is Closed.

        Closing used to change the state alone, leaving the remaining balance in the deferral
        account for good — a liability (or prepaid asset) nothing would ever release. Refusing
        to close while periods are unposted was the other way out, but then Close could only
        ever be pressed when there was nothing left to do (recognition closes a finished entry
        by itself), and the real case — a contract that ended early with nothing refunded —
        had no way to bring the rest into income. A refund is a credit note, which reverses
        its own share; what Close recognizes is what was earned."""
        if self.state != "Running":
            raise UserError("Only a running deferral can be closed.")
        await self._lock_for_recognition()
        DeferredRecognitionLine = get_model("DeferredRecognitionLine")
        today = await company_today(self.company_id)
        # The schedule is frozen while the entry runs (its rule); replacing the unposted
        # periods with the one recognized today is this action's own system write.
        with elevate():
            lines = await DeferredRecognitionLine.filter(deferred=self.id).order_by("sequence ASC").all()
            pending = [line for line in lines if line.state != "Posted"]
            await self.fetch_related("currency")
            step = self._money_step()
            remainder = round_float(sum(line.amount for line in pending), rounding=step)
            if pending:
                await DeferredRecognitionLine.delete(pending)
            if remainder:
                last = (await DeferredRecognitionLine.create(
                    deferred=self,
                    sequence=max([line.sequence for line in lines] or [0]) + 10,
                    recognition_date=today,
                    amount=remainder,
                    cumulative=round_float(self.total_amount, rounding=step),
                    remaining=0.0,
                    state="Draft",
                ))[0]
                await self._post_line(last)
            await self.update(state="Closed")
        if not remainder:
            return {"type": "notify", "message": t("Closed. Nothing was left to recognize.")}
        return {"type": "notify", "message": t(
            "Closed. The remaining {amount} was recognized today.",
            amount=format_monetary(remainder, self.currency, locale=await ambient_number_locale()),
        )}

    async def _lock_for_recognition(self):
        """Hold this entry's row until the work commits. Recognize, Close and the scheduled run
        each read which periods are still unposted and then post them: two at once (a press
        while the daily run reaches the same entry) both read the same period as unposted and
        both posted it. Under the lock the second waits, then reads what the first posted."""
        locked = await get_model("DeferredEntry").filter(id=self.id).select_for_update().first()
        if locked is None or locked.state != "Running":
            raise UserError("Only running entries can recognize.")

    async def _build_board(self):
        """Replace the (draft) schedule with a freshly computed one."""
        DeferredRecognitionLine = get_model("DeferredRecognitionLine")
        await self.fetch_related("lines", "currency")
        for line in self.lines or []:
            if line.state == "Posted":
                raise UserError("Cannot rebuild a schedule that already has posted recognitions.")
            await line.delete()

        step = self._money_step()
        total = round_float(self.total_amount, rounding=step)
        if self.method_period == "By Day":
            schedule = self._daily_schedule(total)
            if len(schedule) != self.method_number:
                await self.update(method_number=max(1, len(schedule)))
        else:
            n = min(self.method_number or 1, _MAX_PERIODS)
            schedule = []
            if total and n >= 1:
                for i, amount in enumerate(self._schedule_amounts(total, n)):
                    # Counted from the start date, never from the previous line: stepping a
                    # month at a time from 31 January drifts to the 28th for good after
                    # February.
                    if self.method_period == "Monthly":
                        schedule.append((self.start_date + relativedelta(months=i), amount))
                    else:
                        schedule.append((self.start_date + relativedelta(years=i), amount))
        # A negative total is a reversal (credit/debit note) and schedules like any other.
        if not total:
            return

        cumulative = 0.0
        for i, (line_date, amount) in enumerate(schedule):
            cumulative = round_float(cumulative + amount, rounding=step)
            await DeferredRecognitionLine.create(
                deferred=self,
                sequence=(i + 1) * 10,
                recognition_date=line_date,
                amount=amount,
                cumulative=cumulative,
                remaining=round_float(total - cumulative, rounding=step),
                state="Draft",
            )

    def _daily_schedule(self, total):
        """[(recognition date, amount)] spreading ``total`` evenly over the days from the start
        to the end date (both inclusive): one slice per calendar month the term touches, sized
        by the days of the term inside it and dated at that month's end (the term's own end
        for the last). The last slice absorbs the rounding so the total is exact."""
        if not self.end_date:
            raise UserError("Set the end date of the term to spread the amount by day.")
        if self.end_date < self.start_date:
            raise UserError("The end date can't be before the start date.")
        total_days = (self.end_date - self.start_date).days + 1
        segments = []
        cursor = self.start_date
        while cursor <= self.end_date and len(segments) < _MAX_PERIODS:
            month_end = cursor.replace(day=calendar.monthrange(cursor.year, cursor.month)[1])
            segment_end = min(month_end, self.end_date)
            segments.append((segment_end, (segment_end - cursor).days + 1))
            cursor = segment_end + timedelta(days=1)
        step = self._money_step()
        schedule = []
        running = 0.0
        for i, (segment_end, days) in enumerate(segments):
            if i == len(segments) - 1:
                amount = round_float(total - running, rounding=step)
            else:
                amount = round_float(total * days / total_days, rounding=step)
                running = round_float(running + amount, rounding=step)
            schedule.append((segment_end, amount))
        return schedule

    def _schedule_amounts(self, total, n):
        """Even straight-line split; the last period absorbs rounding so the total is exact."""
        step = self._money_step()
        per = round_float(total / n, rounding=step)
        amounts = []
        run = 0.0
        for i in range(n):
            if i == n - 1:
                amounts.append(round_float(total - run, rounding=step))
            else:
                amounts.append(per)
                run = round_float(run + per, rounding=step)
        return amounts

    async def action_recognize(self):
        """Post every due (Draft, date ≤ today) recognition line to the GL."""
        if self.state != "Running":
            raise UserError("Only running entries can recognize.")
        await self._lock_for_recognition()
        DeferredRecognitionLine = get_model("DeferredRecognitionLine")
        today = await company_today(self.company_id)
        posted = 0
        # Read under the lock, from the database: a concurrent run may have posted some.
        lines = await DeferredRecognitionLine.filter(deferred=self.id).order_by("sequence ASC").all()
        for line in lines:
            if line.state == "Posted":
                continue
            if line.recognition_date and line.recognition_date <= today:
                await self._post_line(line)
                posted += 1
        lines = await DeferredRecognitionLine.filter(deferred=self.id).all()
        if lines and all(l.state == "Posted" for l in lines):
            await self.update(state="Closed")
        return {"type": "notify", "message": t_plural("Recognized {count} period.", "Recognized {count} periods.", count=posted)}

    async def cron_recognize(cls):
        """Post every due recognition line across all Running deferred entries.

        The recognition schedule is built at confirm time; this runs it — so
        deferred revenue/expense is recognized automatically each period instead
        of a human clicking Recognize. Idempotent: a line already Posted is
        skipped, and each run only posts lines whose date has arrived."""
        running = await cls.filter(state="Running").all()
        for entry_id, company_id in [(entry.id, entry.company_id) for entry in running]:
            # Acting for the entry's own company: its today, its lock date, its accounts.
            with as_company(company_id):
                # Each entry under its own savepoint: one that fails part-way leaves no half-
                # posted recognition behind, and does not take the rest of the run down with it.
                try:
                    async with savepoint():
                        entry = await cls.filter(id=entry_id).first()
                        await entry.action_recognize()
                except Exception as exc:
                    logger.exception("Deferred recognition failed for entry %s", entry_id)
                    # Retried every run — but a fault that repeats leaves income or expense
                    # unrecognized at close, so it is written on the entry, not only logged.
                    entry = await cls.filter(id=entry_id).first()
                    await entry._note_failure_once(t(
                        "Automatic recognition failed, so the periods due are not yet recognized: {error}",
                        error=(str(exc) or t("an unexpected error"))[:300]))

    async def _note_failure_once(self, text):
        """Write a scheduled job's failure on this record — once per distinct error, so a fault
        that repeats every run reads as one standing note, not a new one every day. Its own
        savepoint: it must land although the work it describes was rolled back."""
        Message = get_model("Message")
        try:
            async with savepoint():
                last = await Message.filter(
                    model="DeferredEntry", document=self.id, message_type="Note"
                ).order_by("id DESC").first()
                if last and last.content == text:
                    return
                await Message.create(content=text, model="DeferredEntry", document=self.id, message_type="Note")
        except Exception:
            logger.exception("Could not record a failure on %s %s", "DeferredEntry", self.id)

    async def cancel_with_source(self):
        """Cancel this deferral because the document it came from was cancelled.

        The document's own entry is cancelled, so its income or expense leaves the books;
        the reclassification that moved it into the deferral account and every recognition
        that brought it back must go with it, or the deferral account and P&L would keep
        balances the cancelled document no longer stands behind. Unposted periods are
        dropped — they will never run."""
        if self.state == "Cancelled":
            return
        with elevate():
            await self.fetch_related("lines", "lines__journal_entry", "reclass_entry")
            for line in self.lines or []:
                if line.state == "Posted":
                    if line.journal_entry and line.journal_entry.state == "Posted":
                        await line.journal_entry.cancel()
                else:
                    await line.delete()
            if self.reclass_entry and self.reclass_entry.state == "Posted":
                await self.reclass_entry.cancel()
            await self.update(state="Cancelled")

    async def _accounts(self):
        """(deferral account, recognition account) — each the one set on the entry, else
        its role."""
        await self.fetch_related("deferred_account")
        deferred_account = self.deferred_account
        if not deferred_account:
            deferred_account = await get_model("Account").resolve_role(
                "deferred_revenue" if self.deferral_type == "Revenue" else "deferred_expense",
                company_id=self.company_id,
                required=True,
            )
        return deferred_account, await self._recognition_account()

    async def _recognition_account(self):
        await self.fetch_related("recognition_account")
        if self.recognition_account:
            return self.recognition_account
        return await get_model("Account").resolve_role(
            "default_income" if self.deferral_type == "Revenue" else "default_expense",
            company_id=self.company_id,
            required=True,
        )

    async def _booking_rate(self):
        """(rate, company rounding): one unit of the entry's currency in the company's.

        The source document's own rate when it has one (the deferral is a slice of that
        document, carried at the rate it was booked at), else the rate on the start date —
        one rate for the entry's whole life, because a deferral is a non-monetary balance
        that is never revalued (see the class docstring)."""
        await self.fetch_related("currency", "company", "company__currency", "source_document")
        company_currency = self.company.currency
        rounding = (company_currency.rounding if company_currency else None) or 0.01
        if not self.currency or not company_currency or self.currency.id == company_currency.id:
            return 1.0, rounding
        document = self.source_document
        if document and document.currency_id == self.currency.id and document.exchange_rate:
            return document.exchange_rate, rounding
        rate = await get_model("CurrencyRate").convert(
            1.0, self.currency.id, company_currency.id, self.company_id, self.start_date
        )
        return rate, rounding

    async def _company_amounts(self):
        """{line id: amount in the company's currency} for the whole schedule. Each line is
        converted at the booking rate and the last absorbs the rounding, so the slices add
        up to exactly what the deferral account holds."""
        rate, rounding = await self._booking_rate()
        lines = await get_model("DeferredRecognitionLine").filter(deferred=self.id).order_by("sequence ASC").all()
        # The schedule always adds up to the entry's amount, so its company total is the one
        # the reclassification booked.
        total_company = await self._company_total()
        result = {}
        running = 0.0
        for i, line in enumerate(lines):
            if i == len(lines) - 1:
                result[line.id] = round_float(total_company - running, rounding=rounding)
            else:
                result[line.id] = round_float(line.amount * rate, rounding=rounding)
                running = round_float(running + result[line.id], rounding=rounding)
        return result

    async def _company_total(self):
        """The whole deferral in the company's currency — what the reclassification moves and
        the recognitions add back up to.

        Deferring all a document booked to an account takes exactly what the document booked
        there. The document converted each line on its own (and put the receivable's rounding
        drift on its largest line), so converting the sum once could differ by a cent on a
        multi-line foreign-currency invoice: income kept a cent, or the deferral account was
        left a cent off, for good. A partial or hand-made deferral converts at the booking rate."""
        rate, rounding = await self._booking_rate()
        total = round_float(self.total_amount * rate, rounding=rounding)
        await self.fetch_related("source_document", "currency")
        document = self.source_document
        if document is None or rate == 1.0:
            return total
        recognition_account = await self._recognition_account()
        booked = (await document.deferrable_by_account()).get(recognition_account.id)
        if booked is None:
            return total
        _account, net, company_net = booked
        if company_net is not None and money_is_zero(net - self.total_amount, self.currency):
            return company_net
        return total

    async def _book(self, on_date, debit_account, credit_account, amount, company_amount, label):
        """Post a two-line entry moving `amount` (entry currency; `company_amount` in the
        company's) from `credit_account` to `debit_account`. A negative amount — a reversal —
        is the same movement the other way round."""
        if amount < 0:
            debit_account, credit_account = credit_account, debit_account
            amount, company_amount = -amount, -company_amount
        JournalEntryLine = get_model("JournalEntryLine")
        # The entry's Reference names its source, so searching Journal Entries for the
        # deferral finds it.
        entry = await get_model("JournalEntry").create(
            journal=self.journal, date=on_date, currency=self.currency, reference=label
        )
        await JournalEntryLine.create(
            entry=entry, account=debit_account, debit=company_amount, credit=0.0, label=label,
            currency=self.currency, amount_currency=amount,
        )
        await JournalEntryLine.create(
            entry=entry, account=credit_account, debit=0.0, credit=company_amount, label=label,
            currency=self.currency, amount_currency=-amount,
        )
        await entry.post()
        return entry

    async def _post_line(self, line):
        # Recognition posting is a system consequence of the authorized "Recognize" action.
        # The entry is manageable by invoicing_user, but the GL (Journal/Account reads +
        # JournalEntry/Line writes) is invoicing_admin-only — so post as a system op rather
        # than granting deferred-entry users GL access. Mirrors the asset sub-ledger.
        with elevate():
            await self.fetch_related("journal", "currency")
            deferred_account, recognition_account = await self._accounts()
            company_amount = (await self._company_amounts())[line.id]
            # Never before the deferral itself was booked (a schedule starting before the
            # document's date — a service period already under way, a late invoice): the slice
            # is earned by then, so it is recognized the day the reclassification put it in the
            # deferral account. And never in a closed period (`_open_date`).
            await self.fetch_related("reclass_entry")
            on_date = line.recognition_date
            if self.reclass_entry and self.reclass_entry.date and self.reclass_entry.date > on_date:
                on_date = self.reclass_entry.date
            on_date = await self._open_date(on_date)
            if self.deferral_type == "Revenue":
                label = t("Revenue recognition: {name}", name=self.name)
                # Dr deferred (liability down) / Cr income (up).
                debit_account, credit_account = deferred_account, recognition_account
            else:
                label = t("Expense recognition: {name}", name=self.name)
                # Dr expense (up) / Cr deferred (asset down).
                debit_account, credit_account = recognition_account, deferred_account
            entry = await self._book(
                on_date, debit_account, credit_account, line.amount, company_amount, label
            )
            await line.update(state="Posted", journal_entry=entry)

    async def _default_get(cls, context=None):
        # Open with the journal this would have posted to (editable) rather than a
        # required blank — `Journal.resolve_default` already knows the answer.
        defaults = await super()._default_get(context)
        await get_model("Journal").apply_defaults(defaults, {"journal": "Miscellaneous"})
        return defaults


class DeferredRecognitionLine(Model):
    _verbose_name = "Recognition Line"
    _order_by = ["sequence ASC"]

    # The schedule is fixed once its entry is confirmed: the reclassification booked its total,
    # so editing, adding or deleting a period afterwards — unposted ones included — left the
    # deferral account holding a balance recognition would never take back. Keyed on the
    # entry's state (a posted line only exists under a confirmed entry). Every later write is
    # the system's, elevated: `_post_line` posting a period, `action_close` replacing the
    # unposted ones, `cancel_with_source` dropping them. A new line is refused in `create`.
    _controlled_edits = [{
        "id": "deferral_schedule_fixed",
        "condition": "Q(deferred__state__in=['Running', 'Closed', 'Cancelled'])",
        "message": "The schedule of a confirmed deferral is fixed.",
    }]

    deferred = ManyToOne(
        "DeferredEntry",
        related_name="lines",
        required=True,
        on_delete="CASCADE",
        description="Deferred Entry",
        searchable=True,
    )
    sequence = Integer(default=10, description="Sequence")
    recognition_date = Date(description="Date")
    amount = Monetary(default=0.0, description="Amount", currency_field="currency")
    cumulative = Monetary(default=0.0, description="Cumulative", currency_field="currency")
    remaining = Monetary(default=0.0, description="Remaining", currency_field="currency")
    # Currency the recognition amounts are in — the parent deferred entry's.
    currency = ManyToOne(
        "Currency",
        related_name="deferred_recognition_lines_currency",
        description="Currency",
        related_field="deferred__currency",
        store=False,
        on_delete="SET NULL",
    )
    state = Selection(choices=["Draft", "Posted"], default="Draft", description="Status")
    journal_entry = ManyToOne(
        "JournalEntry",
        related_name="deferred_recognition_lines",
        on_delete="SET NULL",
        description="Journal Entry",
    )

    async def create(cls, records):
        """A period added to a confirmed deferral's schedule is refused, as editing one is (the
        freeze rule on this model bites on saved lines only)."""
        if not elevate_ctx.get():
            ids = set()
            for vals in records:
                value = vals.get("deferred")
                if isinstance(value, dict):
                    value = value.get("id")
                elif isinstance(value, Model):
                    value = value.id
                if value:
                    ids.add(value)
            if ids and await get_model("DeferredEntry").filter(
                Q(id__in=sorted(ids)) & ~Q(state="Draft")
            ).exists():
                raise UserError("The schedule of a confirmed deferral is fixed.")
        return await super().create(records)

    async def get_display_name(self):
        # A schedule line has no name of its own — identify it by deferred entry and date.
        for record in self:
            await record.fetch_related("deferred")
            entry_name = record.deferred.name if record.deferred else ""
            date_str = readable_date(record.recognition_date) if record.recognition_date else ""
            record.display_name = " - ".join(p for p in (entry_name, date_str) if p) or str(record.id)
