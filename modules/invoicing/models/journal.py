# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.jinja_filters import format_localized
from datetime import datetime, timedelta
from collections import defaultdict


async def _cumulative_daily_totals(base_filter):
    """`[(day_label, debit_to_date, credit_to_date)]` for the last 7 days — 3 queries.

    Each point is a RUNNING total (everything posted up to that day), which used to be asked
    for literally: a debit sum and a credit sum per day, fourteen round trips for one
    seven-point chart, per journal on the overview screen. A running total is an opening
    balance plus daily deltas, so that is what is fetched — the balance up to the first day,
    then the movements of the remaining six grouped by date, accumulated here.

    A module-level function, NOT a method: its caller is a compute, where `self` is the whole
    recordset and an underscore attribute read is delegated to the FIRST record.
    """
    JournalEntryLine = get_model("JournalEntryLine")
    today = datetime.today().date()
    days = [today - timedelta(days=offset) for offset in range(7)][::-1]
    first = days[0]

    opening = base_filter & Q(entry__date__lte=first)
    debit = (await JournalEntryLine.filter(opening).sum("debit")) or 0
    credit = (await JournalEntryLine.filter(opening).sum("credit")) or 0

    rows = (
        await JournalEntryLine.filter(
            base_filter & Q(entry__date__gt=first) & Q(entry__date__lte=days[-1])
        )
        .order_by()
        .annotate(debit_total=Sum("debit"), credit_total=Sum("credit"))
        .group_by("entry__date")
        .all()
    )
    deltas = {
        row["entry__date"]: ((row.get("debit_total") or 0), (row.get("credit_total") or 0))
        for row in rows
    }

    series = []
    for day in days:
        if day != first:
            day_debit, day_credit = deltas.get(day, (0, 0))
            debit += day_debit
            credit += day_credit
        series.append((format_localized(day, "%d %b"), debit, credit))
    return series


class Journal(Model):
    _verbose_name = "Journal"
    _track = True
    _order_by = ["sequence ASC"]

    # Translatable because the journals a database STARTS with are ours — "Bank", "Cash",
    # "Miscellaneous", shipped in data/ and read as vocabulary, not as something the
    # customer wrote. Only seeded rows are ever filled in (an authored `identifier` is what
    # marks them); a journal the customer names stays exactly as they typed it. Same reason
    # the chart of accounts is NOT translatable — those names are theirs, and per-country
    # ones are legally meaningful.
    name = Char(
        max_length=255,
        description="Journal Name",
        required=True,
        translate=True,
    )

    type = Selection(
        choices=[
            "Sale",  # Customer invoices
            "Purchase",  # Vendor bills
            "Cash",  # Cash transactions
            "Bank",  # Bank transactions
            "Miscellaneous",  # Adjustments and misc. transactions
        ],
        max_length=30,
        description="Journal Type",
        required=True,
    )
    default_account = ManyToOne(
        "Account",
        related_name="default_on_journals",
        description="Default Account",
        hint="Primary account: AR for Sale, AP for Purchase, Bank/Cash for Bank/Cash journals",
        on_delete="SET NULL",
    )
    payment_debit_account = ManyToOne(
        "Account",
        related_name="payment_debit_journals",
        description="Outstanding Receipts Account",
        hint="Where money received waits until the bank statement shows it (Bank/Cash journals, "
        "when outstanding accounts are in use).",
        on_delete="SET NULL",
        filter="Q(reconcile=True) & Q(type__nin=['Receivable', 'Payable'])",
    )
    payment_credit_account = ManyToOne(
        "Account",
        related_name="payment_credit_journals",
        description="Outstanding Payments Account",
        hint="Where money paid out waits until the bank statement shows it (Bank/Cash journals, "
        "when outstanding accounts are in use).",
        on_delete="SET NULL",
        filter="Q(reconcile=True) & Q(type__nin=['Receivable', 'Payable'])",
    )
    currency = ManyToOne(
        "Currency",
        related_name="journals",
        description="Default Currency",
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="journals",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )
    establishment_state = ManyToOne(
        "CountryState",
        related_name="establishment_journals",
        on_delete="SET NULL",
        description="Establishment",
        hint="Where the branch issuing this journal's documents is, when it is not the "
        "company's own address. A return that reports supplies by region (the UAE's by "
        "emirate) files them here. Blank: the company's state.",
    )
    allowed_accounts = ManyToMany(
        "Account",
        related_name="restricted_journals",
        through="FkAccountJournal",
        description="Allowed Accounts",
    )
    journal_entries = OneToMany(
        "JournalEntry",
        related_name="journal",
        description="Journal Entries",
    )
    entries_count = Integer(description="Journal Entry Count", aggregate=Count("entries"), store=False)
    sequence = Integer(description="Sequence", default=lambda self: self.get_sequence())
    numbering_sequence = ManyToOne(
        "Sequence",
        related_name="journals",
        required=True,
        description="Numbering Sequence",
        hint=(
            "Numbers the documents raised in this journal — invoices in a sales journal, "
            "bills in a purchase journal. In a bank, cash or miscellaneous journal, where "
            "no documents are raised, it numbers the entries."
        ),
        on_delete="RESTRICT",
    )
    reversal_numbering_sequence = ManyToOne(
        "Sequence",
        related_name="refund_journals",
        description="Reversal Numbering Sequence",
        on_delete="SET NULL",
    )

    overview_chart_data = JSON(
        description="Journal Overview Chart Data",
        calculate="get_overview_chart_data",
        store=False,
    )

    async def get_sequence(self):
        if self.type:
            if self.type == ["Sale"]:
                return 10
            elif self.type == ["Purchase"]:
                return 20
            else:
                return 30

    def categorize_dues_by_week(self, documents):
        """
        Categorizes financial documents into different periods based on their due dates.

        Args:
            documents (List[FinancialDocument]): List of financial document instances.

        Returns:
            List[dict]: A list of dictionaries with categorized due amounts.
        """
        today = datetime.today().date()
        start_of_week = today - timedelta(days=today.weekday())  # Monday of this week
        next_week_start = start_of_week + timedelta(weeks=1)

        categories = {
            "Due": 0,  # Overdue documents
            "This Week": 0,  # Due within this week
            "Next Week": 0,  # Due within next week
            "Later": 0,  # Due after next week
        }

        for doc in documents:
            due_date = doc.due_date  # Assuming due_date is a datetime.date object
            if due_date < today:
                categories["Due"] += doc.total_due
            elif today <= due_date < next_week_start:
                categories["This Week"] += doc.total_due
            elif next_week_start <= due_date < next_week_start + timedelta(weeks=1):
                categories["Next Week"] += doc.total_due
            else:
                categories["Later"] += doc.total_due

        # Convert the dictionary into the required list format
        data = [{"period": key, "Due": value} for key, value in categories.items()]

        return data

    @Model.calculate("journal_entries")
    async def get_overview_chart_data(self) -> int:
        """
        Get the chart data for a journal to display on the overview screen.
        Filters by journal's company for multi-company data isolation.
        """
        for record in self:
            await record.fetch_related("company")
            company_filter = Q(company=record.company) if record.company else Q()

            if record.type == "Sale":
                documents = (
                    await get_model("FinancialDocument")
                    .filter(Q(type__in=["Customer Invoice", "Credit Note"]) & Q(state="Posted") & company_filter)
                    .all()
                )
                record.overview_chart_data = record.categorize_dues_by_week(documents)
            elif record.type == "Purchase":
                documents = (
                    await get_model("FinancialDocument")
                    .filter(Q(type__in=["Vendor Bill", "Debit Note"]) & Q(state="Posted") & company_filter)
                    .all()
                )
                record.overview_chart_data = record.categorize_dues_by_week(documents)

            elif record.type == "Bank" or record.type == "Cash":
                await record.fetch_related("default_account")
                base_filter = Q(account=record.default_account) & Q(entry__state="Posted")
                if record.company:
                    base_filter = base_filter & Q(company=record.company)
                series = await _cumulative_daily_totals(base_filter)
                record.overview_chart_data = [
                    {"day": label, "Balance": debit - credit} for label, debit, credit in series
                ]

            else:
                base_filter = Q(entry__journal__type__eq="Miscellaneous") & Q(entry__state="Posted")
                if record.company:
                    base_filter = base_filter & Q(company=record.company)
                series = await _cumulative_daily_totals(base_filter)
                record.overview_chart_data = [
                    {"day": label, "Total": debit} for label, debit, _credit in series
                ]

    async def new_invoice_action(self) -> int:

        return await get_action(
            ctx={"default_type": "Customer Invoice"},
            record_id="New",
            model="FinancialDocument",
        )

    async def new_transaction_action(self) -> int:
        pass

    async def new_bill_action(self) -> int:
        return await get_action(
            ctx={"default_type": "Vendor Bill"},
            record_id="New",
            model="FinancialDocument",
        )

    async def new_entry_action(self) -> int:
        pass

    # ── Outstanding (undeposited) funds resolution ──
    # The "Outstanding Receipts/Payments" in-transit clearing accounts (used when
    # the company enables the outstanding-funds flow) resolve without forcing the
    # user through setup: the journal's configured account → the seeded account by
    # well-known identifier → an auto-provisioned account. The resolved account is
    # wired back onto the journal so it becomes explicit for next time.
    _OUTSTANDING_SPECS = {
        "Receive": ("payment_debit_account", "outstanding_receipts", "1101", "Outstanding Receipts"),
        "Send": ("payment_credit_account", "outstanding_payments", "1102", "Outstanding Payments"),
    }

    async def resolve_outstanding_account(self, payment_type):
        """Return this journal's in-transit clearing account for a Receive/Send
        payment, auto-provisioning it if neither the journal field nor the seeded
        account exists. Never raises for "not configured" — the feature just works."""
        field_name, identifier, code, name = self._OUTSTANDING_SPECS[payment_type]

        if payment_type == "Receive":
            await self.fetch_related("payment_debit_account")
            configured = self.payment_debit_account
        else:
            await self.fetch_related("payment_credit_account")
            configured = self.payment_credit_account
        # A receivable/payable here is a misconfiguration (companies were once created with
        # them): it is the payment's other leg, not money in transit. Resolve the real one,
        # which is wired back below.
        if configured and configured.type not in ("Receivable", "Payable"):
            return configured

        Account = get_model("Account")
        account, _ = await Account.get_or_create(
            identifier=identifier,
            defaults={"code": code, "name": name, "type": "Current Assets", "reconcile": True},
        )

        # Wire back so it is explicit next time (elevated: a regular user posting a
        # payment must be able to complete this one-time backfill).
        with elevate():
            if payment_type == "Receive":
                self.payment_debit_account = account
            else:
                self.payment_credit_account = account
            await self.save()
        return account

    async def resolve_ar_ap_account(cls, company_id, partner_type):
        """Resolve the Receivable (a Customer) / Payable (a Vendor) control account for a
        standalone payment not tied to a specific invoice.

        Keyed on WHO the payment is with, never on which way the money moves: a refund
        paid out to a customer is money leaving the bank, yet it settles the customer's
        credit note on Receivable. Keying it on the direction booked that refund to
        Payable, where nothing it was meant to clear could ever reach it.

        Deterministic on purpose: a company can have several Sale/Purchase journals
        (a seeded default plus custom ones), so "first journal" is ambiguous. Resolve the
        receivable/payable account ROLE (which honours the company's Key Accounts mapping
        and a custom chart); fall back to a Sale/Purchase journal's default control
        account only if the role can't resolve at all."""
        Account = get_model("Account")
        is_customer = partner_type == "Customer"
        role = "accounts_receivable" if is_customer else "accounts_payable"
        account = await Account.resolve_role(role, company_id=company_id, required=False)
        if account:
            return account
        jtype = "Sale" if is_customer else "Purchase"
        journal = await cls.filter(type=jtype, company=company_id).prefetch_related("default_account").first()
        return journal.default_account if journal and journal.default_account else None

    # ── Journal resolution for posting flows ──
    # A company can hold several journals of a type, so there is no single "correct"
    # one — but forcing every fresh signup to configure a journal before it can post
    # (an expense accrual, a payslip, an inventory layer) is a landmine: the account
    # side already resolves without setup via Account.resolve_role, and the journal side
    # must too. Resolve deterministically: the company_scoped setting → the first journal
    # of the wanted type in the company → any journal of that type. A None return (the DB
    # has no such journal at all) is the ONLY genuine "not configured" error a caller
    # should surface.
    async def resolve_default(cls, company_id, journal_type, config_key=None):
        """Resolve a journal of ``journal_type`` for ``company_id`` without forcing setup.

        ``journal_type`` may be a single type or a list (e.g. ``["Bank", "Cash"]``).
        Priority: the ``config_key`` company setting (if set and its journal still exists)
        → the first journal of the type in the company → a journal of that type belonging
        to NO company. Returns ``None`` when the company has nothing suitable.

        It will never return **another company's** journal. It used to ("the first
        anywhere"), which meant a company with no Sale journal of its own silently posted
        its invoices to a different legal entity's journal — an accounting integrity
        break that reads as success. Returning ``None`` instead surfaces as a normal
        "no journal configured" prompt, which is actionable.

        The whole body runs under ``company_scope`` because every read here is
        company-filtered while `company_id` is routinely NOT the reader's selected company
        — a cron over all companies, a settings save against ``env.company_id`` (which
        differs from the selection when the user's default company isn't ticked), or a
        document belonging to a subsidiary. Unscoped, both the configured-journal lookup
        and the per-company read returned nothing and fell through to the fallback."""
        types = [journal_type] if isinstance(journal_type, str) else list(journal_type)
        # Elevated: which journal a document posts to is the books' answer, not the
        # reader's — a purchase manager creating a bill or a subscriptions manager billing
        # now holds no read on Journal, and the posting itself is already elevated.
        with as_company(company_id), elevate():
            if config_key:
                journal_id = await get_model("CompanyConfig").get_value(config_key, company_id)
                if journal_id:
                    journal = await cls.filter(id=journal_id).first()
                    if journal:
                        return journal
            # Ordered: without it "the company's Bank journal" is whichever row the database
            # happens to return, so two identical resolutions can disagree — and a default
            # that moves between form-opens sends takings to a different journal each time.
            journal = await cls.filter(type__in=types, company=company_id).order_by("id ASC").first()
            if not journal:
                journal = await cls.filter(type__in=types, company__isnull=True).order_by("id ASC").first()
        return journal


    async def apply_defaults(cls, defaults, field_type_map, company_id=None):
        """Pre-fill a form's Journal fields from their type, so a form opens showing the
        journal it would have used (editable) instead of a required blank picker.

        The mirror of ``AccountRole.apply_role_defaults``, and for the same reason: a journal
        is resolvable — `resolve_default` already answers "the Bank journal for this company"
        — so making the user pick one is asking a question the system can answer. Whether a
        given model did that was down to whoever wrote it, which is how two models in the same
        app came to behave differently.

        ``field_type_map`` is ``{field_name: journal_type}`` where the type is what
        `resolve_default` takes (a string or a list). Only fills a field not already set in
        `defaults` — a stored value or an explicit override wins — and only when one resolves,
        so a company with no suitable journal still opens blank rather than erroring. Mutates
        and returns `defaults`. Call it from a model's ``_default_get`` after ``super()``.

        Sets the RECORD, not the id: `_default_get` feeds the new-record form, where a bare id
        hydrates into a nameless stub the picker cannot draw.
        """
        if company_id is None:
            company_id = env_ctx.get().company_id
        for field_name, journal_type in field_type_map.items():
            if defaults.get(field_name):
                continue
            journal = await cls.resolve_default(company_id, journal_type)
            if journal:
                defaults[field_name] = journal
        return defaults


class FkAccountJournal(Model):
    account = ManyToOne("Account", related_name="account_journals", on_delete="CASCADE")
    journal = ManyToOne("Journal", related_name="journal_accounts", on_delete="CASCADE")
