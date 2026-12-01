# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.Q import Count

from ._fiscal import fiscal_months, fiscal_year_label
from datetime import date, datetime, timedelta
from dateutil.relativedelta import relativedelta


class InvoicingOverview(Model):
    """
    Invoicing Overview - transient model for displaying KPIs and quick actions.

    All values are computed in _default_get since transient models don't
    persist and computed fields aren't triggered on form load.
    """

    _verbose_name = "Invoicing Overview"
    _transient = True

    # Currency field for formatting monetary values in widgets
    currency = ManyToOne(
        "Currency",
        related_name="invoicing_overviews",
        description="Currency",
        store=False,
        on_delete="SET NULL",
        # The company being acted for — the one answer to "which company?", so the
        # figures read in its currency wherever the overview is opened.
        default=lambda self: get_user_company_currency(self),
    )

    # KPI fields
    ar_total = Monetary(description="Receivables", store=False, currency_field="currency")
    ar_overdue = Monetary(description="Overdue Receivables", store=False, currency_field="currency")
    ap_total = Monetary(description="Payables", store=False, currency_field="currency")
    ap_overdue = Monetary(description="Overdue Payables", store=False, currency_field="currency")
    draft_invoices = Integer(description="Draft Invoices", store=False)
    draft_bills = Integer(description="Draft Bills", store=False)

    # Aging data (for bar charts)
    ar_aging = JSON(description="AR Aging Data", store=False)
    ap_aging = JSON(description="AP Aging Data", store=False)

    # Revenue trends (line chart - this year vs last year by month)
    revenue_trends = JSON(description="Revenue Trends", store=False)

    # Top customers and vendors
    top_customers = JSON(description="Top Customers by Balance", store=False)
    top_vendors = JSON(description="Top Vendors by Balance", store=False)

    # Cash flow chart
    cashflow_chart = JSON(description="Cash Flow Chart Data", store=False)

    async def _default_get(cls, context=None):
        """
        Compute all KPI values when the overview is loaded.

        Every figure is read through the ORM, so it covers only the documents and journal
        items this user may open, and money is added up in the overview's currency: a
        document's amount due is in ITS currency (a journal item's debit/credit in its
        company's), and adding a dollar invoice to a euro one as plain numbers is a figure
        no one can read.
        """
        defaults = await super()._default_get(context)

        env = env_ctx.get()
        company_ids = env.active_company_ids
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        currency = await get_user_company_currency(None)

        today = datetime.today().date()

        # KPIs (AR/AP totals, overdue, draft counts)
        kpi_result = await cls._compute_all_kpis(today, cid, currency)
        defaults.update(kpi_result)

        # AR aging (5 buckets)
        defaults["ar_aging"] = await cls._compute_aging("Customer Invoice", today, cid, currency)

        # AP aging (5 buckets)
        defaults["ap_aging"] = await cls._compute_aging("Vendor Bill", today, cid, currency)

        # Revenue trends (all months, both years)
        defaults["revenue_trends"] = await cls._compute_revenue_trends(cid, currency)

        # Top customers
        defaults["top_customers"] = await cls._compute_top_contacts("Customer Invoice", cid, currency, limit=5)

        # Top vendors
        defaults["top_vendors"] = await cls._compute_top_contacts("Vendor Bill", cid, currency, limit=5)

        # Cash flow chart
        defaults["cashflow_chart"] = await cls._compute_cashflow_chart(cid, currency)

        return defaults

    async def _compute_all_kpis(cls, today, cid, currency):
        """Receivable/payable totals and overdue amounts, and the draft counts."""
        Document = get_model("FinancialDocument")
        open_posted = cid & Q(state="Posted") & Q(total_due__gt=0)
        receivable = open_posted & Q(type="Customer Invoice")
        payable = open_posted & Q(type="Vendor Bill")
        overdue = Q(due_date__lt=today)

        return {
            "ar_total": await Document.filter(receivable).sum("total_due", in_currency=currency),
            "ar_overdue": await Document.filter(receivable & overdue).sum("total_due", in_currency=currency),
            "ap_total": await Document.filter(payable).sum("total_due", in_currency=currency),
            "ap_overdue": await Document.filter(payable & overdue).sum("total_due", in_currency=currency),
            "draft_invoices": await Document.filter(cid & Q(type="Customer Invoice") & Q(state="Draft")).count(),
            "draft_bills": await Document.filter(cid & Q(type="Vendor Bill") & Q(state="Draft")).count(),
        }

    async def _compute_aging(cls, doc_type, today, cid, currency):
        """Aging buckets: amount due per due date, put into buckets here."""
        # Calculate bucket boundaries
        d30 = today - timedelta(days=30)
        d60 = today - timedelta(days=60)
        d90 = today - timedelta(days=90)

        by_due_date = await (
            get_model("FinancialDocument")
            .filter(cid & Q(type=doc_type) & Q(state="Posted") & Q(total_due__gt=0))
            .sum_by("total_due", "due_date", in_currency=currency)
        )

        buckets = {"Current": 0.0, "1-30": 0.0, "31-60": 0.0, "61-90": 0.0, "90+": 0.0}
        for due_date, amount in by_due_date.items():
            # A document with no due date falls in no bucket.
            if due_date is None:
                continue
            if due_date >= today:
                buckets["Current"] += amount
            elif due_date >= d30:
                buckets["1-30"] += amount
            elif due_date >= d60:
                buckets["31-60"] += amount
            elif due_date >= d90:
                buckets["61-90"] += amount
            else:
                buckets["90+"] += amount

        return [{"period": period, "Amount": amount} for period, amount in buckets.items()]

    async def _compute_revenue_trends(cls, cid, currency):
        """Monthly revenue for this fiscal year against the last one.

        The books' year, not the calendar's: a company whose year runs April to March
        compares April with April, and its "this year" is the one its reports close.
        """
        today = datetime.today().date()
        Configuration = get_model("Configuration")
        start, end = await Configuration.fiscal_year(today)
        last_start, last_end = await Configuration.fiscal_year(start - timedelta(days=1))
        this_months, last_months = fiscal_months(start), fiscal_months(last_start)

        # Income booked on posted entries over both years, per entry date. Debit/credit
        # are in each company's own currency, so each part is converted before adding.
        lines = get_model("JournalEntryLine").filter(
            cid
            & Q(account__type__in=["Income", "Other Income"])
            & Q(entry__state="Posted")
            & Q(entry__date__gte=last_start)
            & Q(entry__date__lte=end)
        )
        credits = await lines.sum_by("credit", "entry__date", in_currency=currency)
        debits = await lines.sum_by("debit", "entry__date", in_currency=currency)
        by_day = {day: credits.get(day, 0.0) - debits.get(day, 0.0) for day in set(credits) | set(debits)}

        def month_total(first, last):
            return sum(amount for day, amount in by_day.items() if first <= day <= last)

        this_label = fiscal_year_label(start, end)
        last_label = fiscal_year_label(last_start, last_end)
        data = []
        for (first, last), (prev_first, prev_last) in zip(this_months, last_months):
            entry = {"month": format_localized(first, "%b"), last_label: month_total(prev_first, prev_last)}
            # This year's line stops at the current month rather than dropping to zero.
            if first <= today:
                entry[this_label] = month_total(first, last)
            data.append(entry)
        return data

    async def _compute_top_contacts(cls, doc_type, cid, currency, limit=5):
        """Top contacts by outstanding balance, ranked in the overview's currency."""
        open_docs = get_model("FinancialDocument").filter(
            cid & Q(type=doc_type) & Q(state="Posted") & Q(total_due__gt=0) & Q(contact__isnotnull=True)
        )
        amounts = await open_docs.sum_by("total_due", "contact__id", in_currency=currency)
        rows = await (
            open_docs.order_by()
            .annotate(count=Count("id"))
            .group_by("contact__id", "contact__name")
            .all()
        )
        contacts = [
            {
                "id": row["contact__id"],
                "name": row["contact__name"],
                "amount": amounts.get(row["contact__id"], 0.0),
                "count": int(row["count"]),
            }
            for row in rows
        ]
        contacts.sort(key=lambda contact: contact["amount"], reverse=True)
        return contacts[:limit]

    async def _compute_cashflow_chart(cls, cid, currency):
        """Cash and bank balance at the end of each of the last 7 days."""
        today = datetime.today().date()
        start_date = today - timedelta(days=6)
        days = [start_date + timedelta(days=offset) for offset in range(7)]

        # Posted movements on bank and cash accounts. Debit/credit are in each company's
        # own currency, so each part is converted before adding.
        Line = get_model("JournalEntryLine")
        bank = cid & Q(account__type__in=["Bank", "Cash"]) & Q(entry__state="Posted")
        opening = Line.filter(bank & Q(entry__date__lt=start_date))
        balance = (await opening.sum("debit", in_currency=currency)) - (
            await opening.sum("credit", in_currency=currency)
        )
        window = Line.filter(bank & Q(entry__date__gte=start_date) & Q(entry__date__lte=days[-1]))
        debits = await window.sum_by("debit", "entry__date", in_currency=currency)
        credits = await window.sum_by("credit", "entry__date", in_currency=currency)

        data = []
        for day in days:
            balance += debits.get(day, 0.0) - credits.get(day, 0.0)
            data.append({"day": format_localized(day, "%d %b"), "Balance": balance})
        return data

    # Quick actions
    async def action_open_contact(self, item_id=None, **kwargs):
        """Open the contact behind a row of the overview lists."""
        if not item_id:
            raise UserError("No contact specified.")
        return await get_action(identifier="contacts_action", model="Contact", record_id=item_id)

    async def action_new_invoice(self):
        """Create a new customer invoice."""
        return await get_action(
            identifier="financial_document_customer_invoice_action",
            model="FinancialDocument",
            record_id="new",
        )

    async def action_new_bill(self):
        """Create a new vendor bill."""
        return await get_action(
            identifier="financial_document_vendor_bill_action",
            model="FinancialDocument",
            record_id="new",
        )

    async def action_view_invoices(self):
        """View all invoices."""
        return await get_action(
            identifier="financial_document_customer_invoice_action",
        )

    async def action_view_bills(self):
        """View all bills."""
        return await get_action(
            identifier="financial_document_vendor_bill_action",
        )

    async def action_view_overdue_ar(self):
        """View overdue receivables."""
        today = datetime.today().date().isoformat()
        return await get_action(
            identifier="financial_document_customer_invoice_action",
            global_filter=f"Q(state='Posted') & Q(total_due__gt=0) & Q(due_date__lt='{today}')",
        )

    async def action_view_overdue_ap(self):
        """View overdue payables."""
        today = datetime.today().date().isoformat()
        return await get_action(
            identifier="financial_document_vendor_bill_action",
            global_filter=f"Q(state='Posted') & Q(total_due__gt=0) & Q(due_date__lt='{today}')",
        )
