from fullfinity.engine.base import *
from fullfinity.engine.core.models.action_builder import get_action
from datetime import datetime, timedelta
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
        Uses optimized SQL queries to minimize database round-trips.
        """
        defaults = await super()._default_get(context)

        env = env_ctx.get()
        company_ids = env.active_company_ids
        default_company_id = env.default_company_id

        # Build company filter clause for active companies
        if company_ids:
            placeholders = ", ".join(f"${i + 1}" for i in range(len(company_ids)))
            company_clause = f"AND fd.company_id IN ({placeholders})"
            company_params = list(company_ids)
        else:
            company_clause = ""
            company_params = []

        # Currency always from default company
        Company = get_model("Company")
        if default_company_id:
            company = await Company.filter(id=default_company_id).prefetch_related("currency").first()
            if company and company.currency:
                defaults["currency"] = company.currency

        today = datetime.today().date()

        # Single query for all KPIs (AR/AP totals, overdue, draft counts)
        kpi_result = await cls._compute_all_kpis(env, today, company_clause, company_params)
        defaults.update(kpi_result)

        # Single query for AR aging (5 buckets)
        defaults["ar_aging"] = await cls._compute_aging(env, "Customer Invoice", today, company_clause, company_params)

        # Single query for AP aging (5 buckets)
        defaults["ap_aging"] = await cls._compute_aging(env, "Vendor Bill", today, company_clause, company_params)

        # Single query for revenue trends (all months, both years)
        defaults["revenue_trends"] = await cls._compute_revenue_trends(env, company_ids)

        # Single query for top customers
        defaults["top_customers"] = await cls._compute_top_partners(
            env, "Customer Invoice", company_clause, company_params, limit=5
        )

        # Single query for top vendors
        defaults["top_vendors"] = await cls._compute_top_partners(
            env, "Vendor Bill", company_clause, company_params, limit=5
        )

        # Single query for cash flow chart
        defaults["cashflow_chart"] = await cls._compute_cashflow_chart(env, company_ids)

        return defaults

    async def _compute_all_kpis(cls, env, today, company_clause, company_params):
        """Compute all KPIs in a single query using CASE WHEN."""
        # Build parameter list
        params = [today]
        if company_params:
            params = company_params + params
            today_param = "$2"
        else:
            today_param = "$1"

        query = f"""
            SELECT
                COALESCE(SUM(CASE WHEN type = 'Customer Invoice' AND state = 'Posted' AND total_due > 0 THEN total_due END), 0) as ar_total,
                COALESCE(SUM(CASE WHEN type = 'Customer Invoice' AND state = 'Posted' AND total_due > 0 AND due_date < {today_param} THEN total_due END), 0) as ar_overdue,
                COALESCE(SUM(CASE WHEN type = 'Vendor Bill' AND state = 'Posted' AND total_due > 0 THEN total_due END), 0) as ap_total,
                COALESCE(SUM(CASE WHEN type = 'Vendor Bill' AND state = 'Posted' AND total_due > 0 AND due_date < {today_param} THEN total_due END), 0) as ap_overdue,
                COALESCE(SUM(CASE WHEN type = 'Customer Invoice' AND state = 'Draft' THEN 1 ELSE 0 END), 0) as draft_invoices,
                COALESCE(SUM(CASE WHEN type = 'Vendor Bill' AND state = 'Draft' THEN 1 ELSE 0 END), 0) as draft_bills
            FROM financialdocument fd
            WHERE 1=1 {company_clause}
        """

        row = await env.execute_sql_one(query, *params)

        return {
            "ar_total": float(row["ar_total"]) if row else 0,
            "ar_overdue": float(row["ar_overdue"]) if row else 0,
            "ap_total": float(row["ap_total"]) if row else 0,
            "ap_overdue": float(row["ap_overdue"]) if row else 0,
            "draft_invoices": int(row["draft_invoices"]) if row else 0,
            "draft_bills": int(row["draft_bills"]) if row else 0,
        }

    async def _compute_aging(cls, env, doc_type, today, company_clause, company_params):
        """Compute aging buckets in a single query using CASE WHEN."""
        # Calculate bucket boundaries
        d30 = today - timedelta(days=30)
        d60 = today - timedelta(days=60)
        d90 = today - timedelta(days=90)

        # Build parameter list
        params = [doc_type, today, d30, d60, d90]
        if company_params:
            params = company_params + params
            offset = 2
        else:
            offset = 1

        query = f"""
            SELECT
                COALESCE(SUM(CASE WHEN due_date >= ${offset + 1} THEN total_due END), 0) as current_amt,
                COALESCE(SUM(CASE WHEN due_date < ${offset + 1} AND due_date >= ${offset + 2} THEN total_due END), 0) as d1_30,
                COALESCE(SUM(CASE WHEN due_date < ${offset + 2} AND due_date >= ${offset + 3} THEN total_due END), 0) as d31_60,
                COALESCE(SUM(CASE WHEN due_date < ${offset + 3} AND due_date >= ${offset + 4} THEN total_due END), 0) as d61_90,
                COALESCE(SUM(CASE WHEN due_date < ${offset + 4} THEN total_due END), 0) as d90_plus
            FROM financialdocument fd
            WHERE type = ${offset}
              AND state = 'Posted'
              AND total_due > 0
              {company_clause}
        """

        row = await env.execute_sql_one(query, *params)

        return [
            {"period": "Current", "Amount": float(row["current_amt"]) if row else 0},
            {"period": "1-30", "Amount": float(row["d1_30"]) if row else 0},
            {"period": "31-60", "Amount": float(row["d31_60"]) if row else 0},
            {"period": "61-90", "Amount": float(row["d61_90"]) if row else 0},
            {"period": "90+", "Amount": float(row["d90_plus"]) if row else 0},
        ]

    async def _compute_revenue_trends(cls, env, company_ids):
        """Compute monthly revenue for this year vs last year in a single query."""
        today = datetime.today().date()
        current_year = today.year
        last_year = current_year - 1
        current_month = today.month

        params = [current_year, last_year]
        if company_ids:
            placeholders = ", ".join(f"${i + 3}" for i in range(len(company_ids)))
            company_clause = f"AND jel.company_id IN ({placeholders})"
            params.extend(company_ids)
        else:
            company_clause = ""

        query = f"""
            SELECT
                EXTRACT(YEAR FROM je.date)::int as year,
                EXTRACT(MONTH FROM je.date)::int as month,
                COALESCE(SUM(jel.credit) - SUM(jel.debit), 0) as revenue
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN account a ON a.id = jel.account_id
            WHERE a.type IN ('Income', 'Other Income')
              AND je.state = 'Posted'
              AND EXTRACT(YEAR FROM je.date) IN ($1, $2)
              {company_clause}
            GROUP BY EXTRACT(YEAR FROM je.date), EXTRACT(MONTH FROM je.date)
            ORDER BY year, month
        """

        rows = await env.execute_sql(query, *params)

        # Build lookup dict from results
        revenue_lookup = {}
        for row in rows:
            key = (int(row["year"]), int(row["month"]))
            revenue_lookup[key] = float(row["revenue"])

        # Build output data
        month_names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        data = []

        for month in range(1, 13):
            entry = {
                "month": month_names[month - 1],
                str(last_year): revenue_lookup.get((last_year, month), 0),
            }
            # Only include current year data for months up to current month
            if month <= current_month:
                entry[str(current_year)] = revenue_lookup.get((current_year, month), 0)
            data.append(entry)

        return data

    async def _compute_top_partners(cls, env, doc_type, company_clause, company_params, limit=5):
        """Compute top partners by outstanding balance using GROUP BY."""
        params = [doc_type, limit]
        if company_params:
            params = company_params + params
            offset = 2
        else:
            offset = 1

        query = f"""
            SELECT
                c.id,
                c.name,
                SUM(fd.total_due) as amount,
                COUNT(*) as count
            FROM financialdocument fd
            JOIN contact c ON c.id = fd.contact_id
            WHERE fd.type = ${offset}
              AND fd.state = 'Posted'
              AND fd.total_due > 0
              AND fd.contact_id IS NOT NULL
              {company_clause}
            GROUP BY c.id, c.name
            ORDER BY amount DESC
            LIMIT ${offset + 1}
        """

        rows = await env.execute_sql(query, *params)

        return [
            {
                "id": row["id"],
                "name": row["name"],
                "amount": float(row["amount"]),
                "count": int(row["count"]),
            }
            for row in rows
        ]

    async def _compute_cashflow_chart(cls, env, company_ids):
        """Compute cash flow balance for the last 7 days in a single query."""
        today = datetime.today().date()
        start_date = today - timedelta(days=6)

        params = [start_date]
        if company_ids:
            placeholders = ", ".join(f"${i + 2}" for i in range(len(company_ids)))
            company_clause = f"AND jel.company_id IN ({placeholders})"
            params.extend(company_ids)
        else:
            company_clause = ""

        # Get running balance up to each day
        query = f"""
            WITH bank_accounts AS (
                SELECT id FROM account WHERE type IN ('Bank', 'Cash')
            ),
            date_series AS (
                SELECT d::date as date
                FROM generate_series($1::date, $1::date + interval '6 days', '1 day') d
            ),
            balances AS (
                SELECT
                    ds.date,
                    COALESCE(SUM(jel.debit) - SUM(jel.credit), 0) as balance
                FROM date_series ds
                LEFT JOIN journalentry je ON je.date <= ds.date AND je.state = 'Posted'
                LEFT JOIN journalentryline jel ON jel.entry_id = je.id
                    AND jel.account_id IN (SELECT id FROM bank_accounts)
                    {company_clause}
                GROUP BY ds.date
            )
            SELECT date, balance FROM balances ORDER BY date
        """

        rows = await env.execute_sql(query, *params)

        return [
            {
                "day": row["date"].strftime("%d %b"),
                "Balance": float(row["balance"]) if row["balance"] else 0,
            }
            for row in rows
        ]

    # Quick actions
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
