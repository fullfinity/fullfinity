from fullfinity.engine.base import *
from fullfinity.engine.core.models.action_builder import get_action
from datetime import datetime, timedelta
from collections import defaultdict


class Journal(Model):
    _verbose_name = "Journal"
    _track = True
    _order_by = ["sequence ASC"]

    name = Char(
        max_length=255,
        description="Journal Name",
        required=True,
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
        hint="Receivable account for customer payments (Bank/Cash journals only)",
        on_delete="SET NULL",
    )
    payment_credit_account = ManyToOne(
        "Account",
        related_name="payment_credit_journals",
        description="Outstanding Payments Account",
        hint="Payable account for vendor payments (Bank/Cash journals only)",
        on_delete="SET NULL",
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
    entries_count = Integer(description="Journal Entry Count", calculate="get_entry_count", store=False)
    sequence = Integer(description="Sequence", default=lambda self: self.get_sequence())
    numbering_sequence = ManyToOne(
        "Sequence",
        related_name="journals",
        required=True,
        description="Numbering Sequence",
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
                data = []
                await record.fetch_related("default_account")
                default_account = record.default_account

                today = datetime.today().date()
                last_7_days = [today - timedelta(days=i) for i in range(7)][::-1]

                for day in last_7_days:
                    # Filter by company and Posted entries only
                    base_filter = Q(account=default_account) & Q(entry__date__lte=day) & Q(entry__state="Posted")
                    if record.company:
                        base_filter = base_filter & Q(company=record.company)

                    debit = (await get_model("JournalEntryLine").filter(base_filter).sum("debit")) or 0
                    credit = (await get_model("JournalEntryLine").filter(base_filter).sum("credit")) or 0
                    data.append(
                        {
                            "day": day.strftime("%d %b"),
                            "Balance": debit - credit,
                        }
                    )
                record.overview_chart_data = data if data else [{}]

            else:
                data = []
                today = datetime.today().date()
                last_7_days = [today - timedelta(days=i) for i in range(7)][::-1]
                for day in last_7_days:
                    # Filter by company and Posted entries only
                    base_filter = (
                        Q(entry__journal__type__eq="Miscellaneous") & Q(entry__date__lte=day) & Q(entry__state="Posted")
                    )
                    if record.company:
                        base_filter = base_filter & Q(company=record.company)

                    debit = (await get_model("JournalEntryLine").filter(base_filter).sum("debit")) or 0

                    data.append(
                        {
                            "day": day.strftime("%d %b"),
                            "Total": debit,
                        }
                    )
                record.overview_chart_data = data if data else [{}]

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

    @Model.calculate("journal_entries")
    async def get_entry_count(self) -> int:
        """
        Get the number of journal entries linked to this journal.
        """
        for record in self:
            record.entries_count = await get_model("JournalEntry").filter(journal=record).count()


class FkAccountJournal(Model):
    account = ManyToOne("Account", related_name="account_journals", on_delete="CASCADE")
    journal = ManyToOne("Journal", related_name="journal_accounts", on_delete="CASCADE")
