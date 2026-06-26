from fullfinity.engine.base import *
from datetime import date, timedelta
from collections import defaultdict, OrderedDict


def _safe_replace_year(d, year):
    """Replace year handling Feb 29 → Feb 28 for non-leap years."""
    try:
        return d.replace(year=year)
    except ValueError:
        return d.replace(year=year, day=28)


def _merge_account_lists(current_accounts, prev_accounts, amount_key):
    """
    Merge two flat account lists for comparison.
    Adds prev_<amount_key> to each current account. Appends ghost accounts
    that exist only in the previous period.
    """
    prev_map = {a["account_code"]: a for a in (prev_accounts or [])}
    curr_codes = {a["account_code"] for a in (current_accounts or [])}

    for acct in current_accounts or []:
        prev = prev_map.get(acct["account_code"])
        acct[f"prev_{amount_key}"] = prev[amount_key] if prev else 0

    # Ghost accounts (in previous only)
    for pa in prev_accounts or []:
        if pa["account_code"] not in curr_codes:
            ghost = {**pa, f"prev_{amount_key}": pa[amount_key], amount_key: 0}
            current_accounts.append(ghost)


async def _get_accounts_for_company(Account, account_type: str, company_id: int = None):
    """
    Get accounts of a specific type that are available for the given company.

    Accounts are available if:
    - They have no company restriction (companies is empty), OR
    - They include the specified company in their companies list

    Args:
        Account: Account model class
        account_type: Account type filter (e.g., "Receivable", "Payable", "Income", "Expense")
        company_id: Company ID to filter for (if None, returns accounts with no restriction)

    Returns:
        List of account IDs available for the company
    """
    # Get all accounts of the specified type
    accounts = await Account.filter(type=account_type).prefetch_related("companies").all()

    if not company_id:
        # No company specified - return all accounts of this type
        return [a.id for a in accounts]

    # Filter accounts available for this company
    available_ids = []
    for account in accounts:
        # Account is available if it has no company restrictions OR includes the company
        if not account.companies or any(c.id == company_id for c in account.companies):
            available_ids.append(account.id)

    return available_ids


async def _get_accounts_for_company_by_types(Account, account_types: list, company_id: int = None):
    """
    Get accounts of multiple types that are available for the given company.

    Args:
        Account: Account model class
        account_types: List of account types to filter
        company_id: Company ID to filter for

    Returns:
        List of account IDs available for the company
    """
    accounts = await Account.filter(type__in=account_types).prefetch_related("companies").all()

    if not company_id:
        return [a.id for a in accounts]

    available_ids = []
    for account in accounts:
        if not account.companies or any(c.id == company_id for c in account.companies):
            available_ids.append(account.id)

    return available_ids


async def _get_all_accounts_for_company(Account, company_id: int = None):
    """
    Get all accounts available for the given company.

    Args:
        Account: Account model class
        company_id: Company ID to filter for (if None, returns all accounts)

    Returns:
        List of Account objects available for the company
    """
    accounts = await Account.filter().prefetch_related("companies").all()

    if not company_id:
        return accounts

    # Filter accounts available for this company
    return [a for a in accounts if not a.companies or any(c.id == company_id for c in a.companies)]


def _get_aging_buckets(aging_periods: str):
    """Return aging bucket definitions based on period selection."""
    if aging_periods == "30/60/90/120":
        return [
            ("Current", -9999, 0),
            ("1-30 Days", 1, 30),
            ("31-60 Days", 31, 60),
            ("61-90 Days", 61, 90),
            ("91-120 Days", 91, 120),
            ("120+ Days", 121, 9999),
        ]
    elif aging_periods == "30/60/90":
        return [
            ("Current", -9999, 0),
            ("1-30 Days", 1, 30),
            ("31-60 Days", 31, 60),
            ("61-90 Days", 61, 90),
            ("90+ Days", 91, 9999),
        ]
    else:  # Monthly
        return [
            ("Current", -9999, 0),
            ("1 Month", 1, 30),
            ("2 Months", 31, 60),
            ("3 Months", 61, 90),
            ("4+ Months", 91, 9999),
        ]


async def _aged_report_sql(wizard, account_type: str, balance_expr: str):
    """
    Shared raw SQL implementation for aged receivables/payables reports.

    Uses COALESCE(jel.due_date, je.date) for aging — handles old records
    that don't yet have due_date set.

    Args:
        wizard: The wizard instance (has company, contact, as_of_date, aging_periods)
        account_type: "Receivable" or "Payable"
        balance_expr: SQL expression for balance (debit-credit or credit-debit)
    """
    await wizard.fetch_related("company", "contact")

    env = env_ctx.get()
    as_of = wizard.as_of_date or date.today()
    company_id = wizard.company.id if wizard.company else None

    # Build parameterized WHERE clause
    # Account type filtering is done via JOIN — no separate ORM query needed
    conditions = [
        "je.state = 'Posted'",
        "je.date <= $1",
        "jel.contact_id IS NOT NULL",
        f"a.type = $2",
    ]
    params = [as_of, account_type]
    param_idx = 3

    # Account company restriction: account must have no company restriction
    # OR must include the selected company in its M2M companies
    if company_id:
        conditions.append(f"""(
            NOT EXISTS (SELECT 1 FROM fkaccountcompany ac WHERE ac.account_id = a.id)
            OR EXISTS (SELECT 1 FROM fkaccountcompany ac WHERE ac.account_id = a.id AND ac.company_id = ${param_idx})
        )""")
        conditions.append(f"je.company_id = ${param_idx}")
        params.append(company_id)
        param_idx += 1

    if wizard.contact:
        conditions.append(f"jel.contact_id = ${param_idx}")
        params.append(wizard.contact.id)
        param_idx += 1

    where_clause = " AND ".join(conditions)
    buckets = _get_aging_buckets(wizard.aging_periods)

    # Build CASE WHEN for bucket assignment using days overdue
    # aging_date = COALESCE(jel.due_date, je.date) — falls back to entry date for old data
    aging_date = "COALESCE(jel.due_date, je.date)"
    case_parts = []
    for bucket_name, min_days, max_days in buckets:
        case_parts.append(f"WHEN ($1 - {aging_date}) BETWEEN {min_days} AND {max_days} THEN '{bucket_name}'")
    bucket_case = f"CASE {' '.join(case_parts)} END"

    query = f"""
        SELECT
            c.id as contact_id,
            c.name as contact_name,
            {bucket_case} as bucket,
            {balance_expr} as balance
        FROM journalentryline jel
        JOIN journalentry je ON je.id = jel.entry_id
        JOIN account a ON a.id = jel.account_id
        LEFT JOIN contact c ON c.id = jel.contact_id
        WHERE {where_clause}
        GROUP BY c.id, c.name, bucket
        HAVING {balance_expr} != 0
    """

    rows = await env.execute_sql(query, *params)

    # Pivot SQL rows into the contact_data structure
    contact_data = {}
    for row in rows:
        cid = row["contact_id"]
        if cid not in contact_data:
            contact_data[cid] = {
                "contact_name": row["contact_name"],
                "buckets": {b[0]: 0 for b in buckets},
                "total": 0,
            }
        bucket_name = row["bucket"]
        balance = float(row["balance"])
        if bucket_name and bucket_name in contact_data[cid]["buckets"]:
            contact_data[cid]["buckets"][bucket_name] += balance
            contact_data[cid]["total"] += balance

    # Redistribute negative bucket amounts (payments) against oldest positive buckets.
    # Payments land in "Current" but should reduce the oldest outstanding invoices first.
    bucket_names = [b[0] for b in buckets]
    for d in contact_data.values():
        # Collect negative amounts (excess credits in a bucket)
        surplus = 0
        for bn in bucket_names:
            if d["buckets"][bn] < 0:
                surplus += d["buckets"][bn]  # negative
                d["buckets"][bn] = 0
        # Apply surplus (negative) against oldest buckets first
        if surplus < -0.001:
            for bn in reversed(bucket_names):
                if d["buckets"][bn] > 0 and surplus < -0.001:
                    reduction = min(d["buckets"][bn], -surplus)
                    d["buckets"][bn] -= reduction
                    surplus += reduction

    # Filter out contacts with zero or negative total balance
    contact_data = {cid: d for cid, d in contact_data.items() if d["total"] > 0.001}

    # Compute totals
    bucket_totals = {b[0]: 0 for b in buckets}
    grand_total = 0
    for d in contact_data.values():
        for bn, amt in d["buckets"].items():
            bucket_totals[bn] += amt
        grand_total += d["total"]

    return {
        "as_of_date": as_of.isoformat(),
        "aging_periods": wizard.aging_periods,
        "bucket_names": [b[0] for b in buckets],
        "contacts": list(contact_data.values()),
        "bucket_totals": bucket_totals,
        "grand_total": grand_total,
        "company_name": wizard.company.name if wizard.company else "All Companies",
    }


class AgedReceivablesWizard(Model):
    """
    Aged Receivables Report - shows outstanding customer balances by age.

    Uses journal entry lines (Receivable accounts) as the source of truth.
    All amounts are in COMPANY BASE CURRENCY for proper summation across
    multi-currency invoices.
    """

    _verbose_name = "Aged Receivables Report"
    _transient = True

    as_of_date = Date(
        description="As of Date",
        required=True,
        default=lambda self: date.today(),
    )
    aging_periods = Selection(
        choices=["30/60/90/120", "30/60/90", "Monthly"],
        default="30/60/90/120",
        description="Aging Periods",
    )
    contact = ManyToOne(
        "Contact",
        related_name="aged_receivables_wizards",
        description="Customer",
        hint="Leave empty to include all customers",
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="aged_receivables_wizards",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    async def action_generate_report(self):
        """Generate the Aged Receivables PDF report."""
        data = await self._get_report_data()

        report_action = await get_model("ReportAction").filter(identifier="aged_receivables_report").first()

        if not report_action:
            raise UserError("Aged Receivables report template not found")

        return {
            "type": "report",
            "report_id": report_action.id,
            "model": "AgedReceivablesWizard",
            "report_data": data,
        }

    async def _get_report_data(self):
        """
        Calculate aged receivables using raw SQL for performance.
        Uses jel.due_date (with fallback to je.date for old data).
        """
        return await _aged_report_sql(
            self,
            account_type="Receivable",
            balance_expr="COALESCE(SUM(jel.debit), 0) - COALESCE(SUM(jel.credit), 0)",
        )

    def _empty_report_data(self, as_of):
        """Return empty report structure."""
        buckets = _get_aging_buckets(self.aging_periods)
        return {
            "as_of_date": as_of.isoformat(),
            "aging_periods": self.aging_periods,
            "bucket_names": [b[0] for b in buckets],
            "contacts": [],
            "bucket_totals": {b[0]: 0 for b in buckets},
            "grand_total": 0,
            "company_name": self.company.name if self.company else "All Companies",
        }


class AgedPayablesWizard(Model):
    """
    Aged Payables Report - shows outstanding vendor balances by age.

    Uses journal entry lines (Payable accounts) as the source of truth.
    All amounts are in COMPANY BASE CURRENCY for proper summation across
    multi-currency bills.
    """

    _verbose_name = "Aged Payables Report"
    _transient = True

    as_of_date = Date(
        description="As of Date",
        required=True,
        default=lambda self: date.today(),
    )
    aging_periods = Selection(
        choices=["30/60/90/120", "30/60/90", "Monthly"],
        default="30/60/90/120",
        description="Aging Periods",
    )
    contact = ManyToOne(
        "Contact",
        related_name="aged_payables_wizards",
        description="Vendor",
        hint="Leave empty to include all vendors",
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="aged_payables_wizards",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    async def action_generate_report(self):
        """Generate the Aged Payables PDF report."""
        data = await self._get_report_data()

        report_action = await get_model("ReportAction").filter(identifier="aged_payables_report").first()

        if not report_action:
            raise UserError("Aged Payables report template not found")

        return {
            "type": "report",
            "report_id": report_action.id,
            "model": "AgedPayablesWizard",
            "report_data": data,
        }

    async def _get_report_data(self):
        """
        Calculate aged payables using raw SQL for performance.
        Uses jel.due_date (with fallback to je.date for old data).
        """
        return await _aged_report_sql(
            self,
            account_type="Payable",
            balance_expr="COALESCE(SUM(jel.credit), 0) - COALESCE(SUM(jel.debit), 0)",
        )

    def _empty_report_data(self, as_of):
        """Return empty report structure."""
        buckets = _get_aging_buckets(self.aging_periods)
        return {
            "as_of_date": as_of.isoformat(),
            "aging_periods": self.aging_periods,
            "bucket_names": [b[0] for b in buckets],
            "contacts": [],
            "bucket_totals": {b[0]: 0 for b in buckets},
            "grand_total": 0,
            "company_name": self.company.name if self.company else "All Companies",
        }


class ProfitLossWizard(Model):
    """
    Profit & Loss Report - IFRS 18 compliant structure.

    Categories:
    - Revenue (Income, Other Income)
    - Cost of Sales (Cost of Revenue)
    - Operating Expenses (Expense)
    - Depreciation (Depreciation)
    - Finance Costs (Finance Cost)

    Subtotals:
    - Gross Profit = Revenue - Cost of Sales
    - Operating Profit = Gross Profit - Operating Expenses - Depreciation
    - Profit Before Tax = Operating Profit - Finance Costs
    - Net Profit = Profit Before Tax (tax not yet implemented)
    """

    _verbose_name = "Profit & Loss Report"
    _transient = True

    date_from = Date(
        description="From Date",
        required=True,
        default=lambda self: date.today().replace(month=1, day=1),
    )
    date_to = Date(
        description="To Date",
        required=True,
        default=lambda self: date.today(),
    )
    company = ManyToOne(
        "Company",
        related_name="profit_loss_wizards",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )
    comparison = Selection(
        choices=["None", "Previous Period", "Previous Year"],
        default="None",
        description="Comparison",
    )

    async def action_generate_report(self):
        """Generate the Profit & Loss PDF report."""
        data = await self._get_report_data()

        # Comparison mode
        if self.comparison and self.comparison != "None":
            if self.comparison == "Previous Period":
                duration = (self.date_to - self.date_from).days + 1
                prev_to = self.date_from - timedelta(days=1)
                prev_from = prev_to - timedelta(days=duration - 1)
            else:  # previous_year
                prev_from = _safe_replace_year(self.date_from, self.date_from.year - 1)
                prev_to = _safe_replace_year(self.date_to, self.date_to.year - 1)

            PL = get_model("ProfitLossWizard")
            comp_wizard = await PL.new(
                {
                    "date_from": prev_from,
                    "date_to": prev_to,
                    "company": self.company.id if self.company else None,
                }
            )
            prev_data = await comp_wizard._get_report_data()

            # Merge account lists
            acct_keys = [
                ("revenue_accounts", "amount"),
                ("other_income_accounts", "amount"),
                ("cost_of_sales_accounts", "amount"),
                ("operating_expense_accounts", "amount"),
                ("depreciation_accounts", "amount"),
                ("finance_cost_accounts", "amount"),
            ]
            for key, amt_key in acct_keys:
                _merge_account_lists(data.get(key, []), prev_data.get(key, []), amt_key)

            # Add prev_ totals
            for k in [
                "total_revenue",
                "total_other_income",
                "total_cost_of_sales",
                "total_operating_expenses",
                "total_depreciation",
                "total_finance_costs",
                "gross_profit",
                "operating_profit",
                "profit_before_tax",
                "net_profit",
            ]:
                data[f"prev_{k}"] = prev_data.get(k, 0)

            data["has_comparison"] = True
            data["comparison_label"] = f"{prev_from} to {prev_to}"

        report_action = await get_model("ReportAction").filter(identifier="profit_loss_report").first()

        if not report_action:
            raise UserError("Profit & Loss report template not found")

        return {
            "type": "report",
            "report_id": report_action.id,
            "model": "ProfitLossWizard",
            "report_data": data,
        }

    async def _get_report_data(self):
        """
        Calculate profit & loss data with IFRS 18 structure.

        All amounts are in COMPANY BASE CURRENCY (from debit/credit fields).

        Optimized: Single SQL query with GROUP BY instead of multiple ORM queries.
        """
        await self.fetch_related("company")

        env = env_ctx.get()
        company_id = self.company.id if self.company else None

        # P&L account types
        pl_types = ["Income", "Other Income", "Cost of Revenue", "Expense", "Depreciation", "Finance Cost"]

        # Single SQL query to get all P&L balances grouped by account
        company_clause = "AND je.company_id = $3" if company_id else ""
        params = [self.date_from, self.date_to]
        if company_id:
            params.append(company_id)

        query = f"""
            SELECT
                a.id as account_id,
                a.name as account_name,
                a.code as account_code,
                a.type as account_type,
                COALESCE(SUM(jel.debit), 0) as total_debit,
                COALESCE(SUM(jel.credit), 0) as total_credit
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN account a ON a.id = jel.account_id
            WHERE je.state = 'Posted'
              AND je.date >= $1
              AND je.date <= $2
              AND a.type IN ('Income', 'Other Income', 'Cost of Revenue', 'Expense', 'Depreciation', 'Finance Cost')
              {company_clause}
            GROUP BY a.id, a.name, a.code, a.type
            ORDER BY a.code
        """

        rows = await env.execute_sql(query, *params)

        # Map account types to categories
        type_to_category = {
            "Income": "revenue",
            "Other Income": "other_income",
            "Cost of Revenue": "cost_of_sales",
            "Expense": "operating_expenses",
            "Depreciation": "depreciation",
            "Finance Cost": "finance_costs",
        }

        # Group by category
        category_accounts = {cat: {} for cat in type_to_category.values()}

        for row in rows:
            cat = type_to_category.get(row["account_type"])
            if not cat:
                continue

            # Income types: credit - debit
            # Expense types: debit - credit
            if cat in ["revenue", "other_income"]:
                amount = float(row["total_credit"]) - float(row["total_debit"])
            else:
                amount = float(row["total_debit"]) - float(row["total_credit"])

            category_accounts[cat][row["account_id"]] = {
                "account_name": row["account_name"],
                "account_code": row["account_code"],
                "amount": amount,
            }

        # Calculate totals
        def sum_category(cat):
            return sum(a["amount"] for a in category_accounts[cat].values())

        def sorted_accounts(cat):
            return sorted(category_accounts[cat].values(), key=lambda x: x["account_code"])

        total_revenue = sum_category("revenue")
        total_other_income = sum_category("other_income")
        total_cost_of_sales = sum_category("cost_of_sales")
        total_operating_expenses = sum_category("operating_expenses")
        total_depreciation = sum_category("depreciation")
        total_finance_costs = sum_category("finance_costs")

        # IFRS subtotals
        gross_profit = total_revenue - total_cost_of_sales
        operating_profit = gross_profit - total_operating_expenses - total_depreciation
        profit_before_tax = operating_profit + total_other_income - total_finance_costs
        net_profit = profit_before_tax  # Tax not yet implemented

        return {
            "date_from": self.date_from.isoformat(),
            "date_to": self.date_to.isoformat(),
            "company_name": self.company.name if self.company else "All Companies",
            # Account details by category
            "revenue_accounts": sorted_accounts("revenue"),
            "other_income_accounts": sorted_accounts("other_income"),
            "cost_of_sales_accounts": sorted_accounts("cost_of_sales"),
            "operating_expense_accounts": sorted_accounts("operating_expenses"),
            "depreciation_accounts": sorted_accounts("depreciation"),
            "finance_cost_accounts": sorted_accounts("finance_costs"),
            # Category totals
            "total_revenue": total_revenue,
            "total_other_income": total_other_income,
            "total_cost_of_sales": total_cost_of_sales,
            "total_operating_expenses": total_operating_expenses,
            "total_depreciation": total_depreciation,
            "total_finance_costs": total_finance_costs,
            # IFRS subtotals
            "gross_profit": gross_profit,
            "operating_profit": operating_profit,
            "profit_before_tax": profit_before_tax,
            "net_profit": net_profit,
        }


class TrialBalanceWizard(Model):
    """
    Trial Balance Report - shows debit/credit totals for all accounts.

    Uses journal entry lines as the source of truth.
    All amounts are in COMPANY BASE CURRENCY for proper summation across
    multi-currency transactions.
    """

    _verbose_name = "Trial Balance Report"
    _transient = True

    as_of_date = Date(
        description="As of Date",
        required=True,
        default=lambda self: date.today(),
    )
    company = ManyToOne(
        "Company",
        related_name="trial_balance_wizards",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    async def action_generate_report(self):
        """Generate the Trial Balance PDF report."""
        # Compute report data
        data = await self._get_report_data()

        # Get the report action ID
        report_action = await get_model("ReportAction").filter(identifier="trial_balance_report").first()

        if not report_action:
            raise UserError("Trial Balance report template not found")

        # Return report generation instruction with computed data
        return {
            "type": "report",
            "report_id": report_action.id,
            "model": "TrialBalanceWizard",
            "report_data": data,
        }

    async def _get_report_data(self):
        """
        Calculate trial balance from journal entry lines.

        All amounts are in COMPANY BASE CURRENCY (from debit/credit fields).
        This ensures correct summation across multi-currency transactions.

        Optimized: Uses raw SQL with GROUP BY - single query instead of fetching all accounts.
        """
        await self.fetch_related("company")

        env = env_ctx.get()
        company_id = self.company.id if self.company else None

        # Single SQL query to get all balances grouped by account
        company_clause = "AND je.company_id = $2" if company_id else ""
        params = [self.as_of_date]
        if company_id:
            params.append(company_id)

        query = f"""
            SELECT
                a.id as account_id,
                a.name as account_name,
                a.code as account_code,
                a.type as account_type,
                COALESCE(SUM(jel.debit), 0) as total_debit,
                COALESCE(SUM(jel.credit), 0) as total_credit
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN account a ON a.id = jel.account_id
            WHERE je.state = 'Posted'
              AND je.date <= $1
              {company_clause}
            GROUP BY a.id, a.name, a.code, a.type
            ORDER BY a.code
        """

        rows = await env.execute_sql(query, *params)

        # Build balances from SQL results
        sorted_balances = [
            {
                "account_name": row["account_name"],
                "account_code": row["account_code"],
                "account_type": row["account_type"],
                "debit": float(row["total_debit"]),
                "credit": float(row["total_credit"]),
            }
            for row in rows
        ]

        total_debit = sum(b["debit"] for b in sorted_balances)
        total_credit = sum(b["credit"] for b in sorted_balances)

        return {
            "as_of_date": self.as_of_date.isoformat(),
            "accounts": sorted_balances,
            "total_debit": total_debit,
            "total_credit": total_credit,
            "is_balanced": abs(total_debit - total_credit) < 0.01,
            "company_name": self.company.name if self.company else "All Companies",
        }


class GeneralLedgerWizard(Model):
    """
    General Ledger Report - shows detailed transaction history by account.

    Uses journal entry lines as the source of truth.
    All amounts are in COMPANY BASE CURRENCY for proper summation across
    multi-currency transactions.
    """

    _verbose_name = "General Ledger Report"
    _transient = True

    date_from = Date(
        description="From Date",
        required=True,
        default=lambda self: date.today().replace(month=1, day=1),
    )
    date_to = Date(
        description="To Date",
        required=True,
        default=lambda self: date.today(),
    )
    account = ManyToOne(
        "Account",
        related_name="general_ledger_wizards",
        description="Account",
        hint="Leave empty to include all accounts",
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="general_ledger_wizards",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    async def action_generate_report(self):
        """Generate the General Ledger PDF report."""
        # Compute report data
        data = await self._get_report_data()

        # Get the report action ID
        report_action = await get_model("ReportAction").filter(identifier="general_ledger_report").first()

        if not report_action:
            raise UserError("General Ledger report template not found")

        # Return report generation instruction with computed data
        return {
            "type": "report",
            "report_id": report_action.id,
            "model": "GeneralLedgerWizard",
            "report_data": data,
        }

    async def _get_report_data(self):
        """
        Calculate general ledger from journal entry lines.

        All amounts are in COMPANY BASE CURRENCY (from debit/credit fields).
        This ensures correct summation and running balances across
        multi-currency transactions.

        Optimized: fetches data first, then only loads accounts that have data.
        """
        await self.fetch_related("company", "account")

        env = env_ctx.get()
        Account = get_model("Account")

        company_id = self.company.id if self.company else None
        company_clause = "AND je.company_id = $2" if company_id else ""

        # If specific account selected, filter by it
        if self.account:
            await self.account.fetch_related("companies")
            if self.account.companies and company_id:
                if not any(c.id == company_id for c in self.account.companies):
                    raise UserError(
                        f"Account '{self.account.code} - {self.account.name}' "
                        f"is not available for the selected company."
                    )
            account_filter = "AND jel.account_id = $3"
            base_params = [self.date_from]
            if company_id:
                base_params.append(company_id)
            base_params.append(self.account.id)
        else:
            account_filter = ""
            base_params = [self.date_from]
            if company_id:
                base_params.append(company_id)

        # Query 1: Get opening balances - only accounts with prior data
        opening_query = f"""
            SELECT
                jel.account_id,
                COALESCE(SUM(jel.debit), 0) as total_debit,
                COALESCE(SUM(jel.credit), 0) as total_credit
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            WHERE je.state = 'Posted'
              AND je.date < $1
              {company_clause}
              {account_filter}
            GROUP BY jel.account_id
        """
        opening_rows = await env.execute_sql(opening_query, *base_params)
        opening_balances = {
            row["account_id"]: float(row["total_debit"]) - float(row["total_credit"]) for row in opening_rows
        }

        # Query 2: Get period lines - build params for period query
        if self.account:
            period_company_clause = "AND je.company_id = $3" if company_id else ""
            period_account_filter = f"AND jel.account_id = ${4 if company_id else 3}"
            period_params = [self.date_from, self.date_to]
            if company_id:
                period_params.append(company_id)
            period_params.append(self.account.id)
        else:
            period_company_clause = "AND je.company_id = $3" if company_id else ""
            period_account_filter = ""
            period_params = [self.date_from, self.date_to]
            if company_id:
                period_params.append(company_id)

        period_query = f"""
            SELECT
                jel.id,
                jel.account_id,
                jel.debit,
                jel.credit,
                jel.label,
                je.date as entry_date,
                c.name as contact_name
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            LEFT JOIN contact c ON c.id = jel.contact_id
            WHERE je.state = 'Posted'
              AND je.date >= $1
              AND je.date <= $2
              {period_company_clause}
              {period_account_filter}
            ORDER BY jel.account_id, je.date, jel.id
        """
        period_rows = await env.execute_sql(period_query, *period_params)

        # Group period lines by account
        lines_by_account = defaultdict(list)
        for row in period_rows:
            lines_by_account[row["account_id"]].append(row)

        # Collect unique account IDs that have data (opening balance OR period lines)
        account_ids_with_data = set(opening_balances.keys()) | set(lines_by_account.keys())

        if not account_ids_with_data:
            return {
                "date_from": self.date_from.isoformat(),
                "date_to": self.date_to.isoformat(),
                "accounts": [],
                "company_name": self.company.name if self.company else "All Companies",
            }

        # Fetch only accounts that have data (much faster than fetching all 18k+ accounts)
        accounts = await Account.filter(id__in=list(account_ids_with_data)).all()
        account_lookup = {a.id: a for a in accounts}

        # Sort account IDs by account code for consistent ordering
        sorted_account_ids = sorted(
            account_ids_with_data, key=lambda aid: account_lookup.get(aid).code or "" if account_lookup.get(aid) else ""
        )

        # Build report data for each account
        account_data = []
        for account_id in sorted_account_ids:
            account = account_lookup.get(account_id)
            if not account:
                continue

            opening_balance = opening_balances.get(account_id, 0)
            period_lines = lines_by_account.get(account_id, [])

            # Build entry details with running balance
            entries = []
            running_balance = opening_balance
            period_debit = 0
            period_credit = 0

            for line in period_lines:
                debit = float(line["debit"] or 0)
                credit = float(line["credit"] or 0)
                running_balance += debit - credit
                period_debit += debit
                period_credit += credit

                entries.append(
                    {
                        "date": line["entry_date"].isoformat() if line["entry_date"] else "",
                        "label": line["label"] or "",
                        "contact": line["contact_name"] or "",
                        "debit": debit,
                        "credit": credit,
                        "balance": running_balance,
                    }
                )

            account_data.append(
                {
                    "account_name": account.display_name or account.name,
                    "account_code": account.code,
                    "opening_balance": opening_balance,
                    "entries": entries,
                    "period_debit": period_debit,
                    "period_credit": period_credit,
                    "closing_balance": opening_balance + period_debit - period_credit,
                }
            )

        return {
            "date_from": self.date_from.isoformat(),
            "date_to": self.date_to.isoformat(),
            "accounts": account_data,
            "company_name": self.company.name if self.company else "All Companies",
        }


class BalanceSheetWizard(Model):
    """
    Balance Sheet Report - IAS 1 compliant structure.

    Categories:
    Assets:
    - Current Assets (Bank and Cash, Receivable, Current Assets, Prepayments)
    - Non-Current Assets (Fixed Assets, Non-Current Assets)

    Liabilities:
    - Current Liabilities (Payable, Current Liability, Credit Card)
    - Non-Current Liabilities (Non-Current Liability)

    Equity:
    - Equity (Equity, Current Year Earnings + calculated net profit)
    """

    _verbose_name = "Balance Sheet Report"
    _transient = True

    as_of_date = Date(
        description="As of Date",
        required=True,
        default=lambda self: date.today(),
    )
    company = ManyToOne(
        "Company",
        related_name="balance_sheet_wizards",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )
    comparison = Selection(
        choices=["None", "Previous Period", "Previous Year"],
        default="None",
        description="Comparison",
    )

    async def action_generate_report(self):
        """Generate the Balance Sheet PDF report."""
        data = await self._get_report_data()

        # Comparison mode
        if self.comparison and self.comparison != "None":
            if self.comparison == "Previous Period":
                year_start = self.as_of_date.replace(month=1, day=1)
                days_from_start = (self.as_of_date - year_start).days
                prev_as_of = self.as_of_date - timedelta(days=days_from_start + 1)
            else:  # previous_year
                prev_as_of = _safe_replace_year(self.as_of_date, self.as_of_date.year - 1)

            BS = get_model("BalanceSheetWizard")
            comp_wizard = await BS.new(
                {
                    "as_of_date": prev_as_of,
                    "company": self.company.id if self.company else None,
                }
            )
            prev_data = await comp_wizard._get_report_data()

            # Merge account lists
            acct_keys = [
                ("current_asset_accounts", "balance"),
                ("non_current_asset_accounts", "balance"),
                ("current_liability_accounts", "balance"),
                ("non_current_liability_accounts", "balance"),
                ("equity_accounts", "balance"),
            ]
            for key, amt_key in acct_keys:
                _merge_account_lists(data.get(key, []), prev_data.get(key, []), amt_key)

            # Add prev_ totals
            for k in [
                "total_current_assets",
                "total_non_current_assets",
                "total_assets",
                "total_current_liabilities",
                "total_non_current_liabilities",
                "total_liabilities",
                "total_equity",
                "total_liabilities_equity",
                "retained_earnings",
            ]:
                data[f"prev_{k}"] = prev_data.get(k, 0)

            data["has_comparison"] = True
            data["comparison_label"] = str(prev_as_of)

        report_action = await get_model("ReportAction").filter(identifier="balance_sheet_report").first()

        if not report_action:
            raise UserError("Balance Sheet report template not found")

        return {
            "type": "report",
            "report_id": report_action.id,
            "model": "BalanceSheetWizard",
            "report_data": data,
        }

    async def _get_report_data(self):
        """
        Calculate balance sheet data with IAS 1 structure.

        All amounts are in COMPANY BASE CURRENCY (from debit/credit fields).

        Optimized: Single SQL query with GROUP BY instead of multiple ORM queries.
        """
        await self.fetch_related("company")

        env = env_ctx.get()
        company_id = self.company.id if self.company else None

        # All account types we need (BS + P&L for retained earnings)
        bs_types = [
            "Bank and Cash",
            "Receivable",
            "Current Assets",
            "Prepayments",
            "Fixed Assets",
            "Non-Current Assets",
            "Payable",
            "Current Liability",
            "Credit Card",
            "Non-Current Liability",
            "Equity",
            "Current Year Earnings",
        ]
        pl_types = ["Income", "Other Income", "Cost of Revenue", "Expense", "Depreciation", "Finance Cost"]
        all_types = bs_types + pl_types

        # Single SQL query to get all balances grouped by account
        company_clause = "AND je.company_id = $2" if company_id else ""
        params = [self.as_of_date]
        if company_id:
            params.append(company_id)

        query = f"""
            SELECT
                a.id as account_id,
                a.name as account_name,
                a.code as account_code,
                a.type as account_type,
                COALESCE(SUM(jel.debit), 0) as total_debit,
                COALESCE(SUM(jel.credit), 0) as total_credit
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN account a ON a.id = jel.account_id
            WHERE je.state = 'Posted'
              AND je.date <= $1
              {company_clause}
            GROUP BY a.id, a.name, a.code, a.type
            ORDER BY a.code
        """

        rows = await env.execute_sql(query, *params)

        # Map account types to BS categories
        type_to_category = {
            "Bank and Cash": "current_assets",
            "Receivable": "current_assets",
            "Current Assets": "current_assets",
            "Prepayments": "current_assets",
            "Fixed Assets": "non_current_assets",
            "Non-Current Assets": "non_current_assets",
            "Payable": "current_liabilities",
            "Current Liability": "current_liabilities",
            "Credit Card": "current_liabilities",
            "Non-Current Liability": "non_current_liabilities",
            "Equity": "equity",
            "Current Year Earnings": "equity",
        }

        # Initialize category accounts
        category_accounts = {
            "current_assets": {},
            "non_current_assets": {},
            "current_liabilities": {},
            "non_current_liabilities": {},
            "equity": {},
        }

        # Calculate retained earnings from P&L accounts
        retained_earnings = 0

        for row in rows:
            account_type = row["account_type"]
            total_debit = float(row["total_debit"])
            total_credit = float(row["total_credit"])

            # Check if it's a P&L account (for retained earnings)
            if account_type in pl_types:
                if account_type in ["Income", "Other Income"]:
                    retained_earnings += total_credit - total_debit
                else:
                    retained_earnings -= total_debit - total_credit
                continue

            # Check if it's a BS account
            cat = type_to_category.get(account_type)
            if not cat:
                continue

            # Assets: debit - credit
            # Liabilities & Equity: credit - debit
            if cat in ["current_assets", "non_current_assets"]:
                balance = total_debit - total_credit
            else:
                balance = total_credit - total_debit

            category_accounts[cat][row["account_id"]] = {
                "account_name": row["account_name"],
                "account_code": row["account_code"],
                "balance": balance,
            }

        # Calculate totals
        def sum_category(cat):
            return sum(a["balance"] for a in category_accounts[cat].values())

        def sorted_accounts(cat):
            return sorted(category_accounts[cat].values(), key=lambda x: x["account_code"])

        total_current_assets = sum_category("current_assets")
        total_non_current_assets = sum_category("non_current_assets")
        total_assets = total_current_assets + total_non_current_assets

        total_current_liabilities = sum_category("current_liabilities")
        total_non_current_liabilities = sum_category("non_current_liabilities")
        total_liabilities = total_current_liabilities + total_non_current_liabilities

        total_equity = sum_category("equity") + retained_earnings
        total_liabilities_equity = total_liabilities + total_equity

        return {
            "as_of_date": self.as_of_date.isoformat(),
            "company_name": self.company.name if self.company else "All Companies",
            # Account details by category
            "current_asset_accounts": sorted_accounts("current_assets"),
            "non_current_asset_accounts": sorted_accounts("non_current_assets"),
            "current_liability_accounts": sorted_accounts("current_liabilities"),
            "non_current_liability_accounts": sorted_accounts("non_current_liabilities"),
            "equity_accounts": sorted_accounts("equity"),
            "retained_earnings": retained_earnings,
            # Category totals
            "total_current_assets": total_current_assets,
            "total_non_current_assets": total_non_current_assets,
            "total_assets": total_assets,
            "total_current_liabilities": total_current_liabilities,
            "total_non_current_liabilities": total_non_current_liabilities,
            "total_liabilities": total_liabilities,
            "total_equity": total_equity,
            "total_liabilities_equity": total_liabilities_equity,
            # Balance check
            "is_balanced": abs(total_assets - total_liabilities_equity) < 0.01,
        }


class LedgerReportWizard(Model):
    """
    Ledger Report - shows detailed transaction history for a selected contact.

    Groups journal entry lines by account (Receivable/Payable) for the
    selected contact, showing opening balance, individual transactions
    with running balance, and closing balance per account.
    """

    _verbose_name = "Ledger Report"
    _transient = True

    date_from = Date(
        description="From Date",
        required=True,
        default=lambda self: date.today().replace(month=1, day=1),
    )
    date_to = Date(
        description="To Date",
        required=True,
        default=lambda self: date.today(),
    )
    contact = ManyToOne(
        "Contact",
        related_name="ledger_report_wizards",
        description="Contact",
        required=True,
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="ledger_report_wizards",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    async def action_generate_report(self):
        """Generate the Ledger PDF report."""
        if not self.contact:
            raise UserError("Please select a contact to generate the ledger report.")

        data = await self._get_report_data()

        report_action = await get_model("ReportAction").filter(identifier="ledger_report").first()

        if not report_action:
            raise UserError("Ledger report template not found")

        return {
            "type": "report",
            "report_id": report_action.id,
            "model": "LedgerReportWizard",
            "report_data": data,
        }

    async def _get_report_data(self):
        """
        Calculate ledger for the selected contact.

        Groups by account with opening balance and running balance.
        Focuses on Receivable and Payable accounts.
        """
        await self.fetch_related("company", "contact")

        if not self.contact:
            return {
                "date_from": self.date_from.isoformat(),
                "date_to": self.date_to.isoformat(),
                "company_name": self.company.name if self.company else "All Companies",
                "contact_name": "",
                "accounts": [],
            }

        env = env_ctx.get()
        company_id = self.company.id if self.company else None
        contact_id = self.contact.id

        # --- Opening balance query ---
        opening_conditions = [
            "je.state = 'Posted'",
            "a.type IN ('Receivable', 'Payable')",
            "je.date < $1",
            f"jel.contact_id = $2",
        ]
        opening_params = [self.date_from, contact_id]
        oidx = 3

        if company_id:
            opening_conditions.append(f"je.company_id = ${oidx}")
            opening_params.append(company_id)
            oidx += 1

        opening_where = " AND ".join(opening_conditions)
        opening_query = f"""
            SELECT
                jel.account_id,
                a.code as account_code,
                a.name as account_name,
                COALESCE(SUM(jel.debit), 0) as total_debit,
                COALESCE(SUM(jel.credit), 0) as total_credit
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN account a ON a.id = jel.account_id
            WHERE {opening_where}
            GROUP BY jel.account_id, a.code, a.name
        """
        opening_rows = await env.execute_sql(opening_query, *opening_params)

        opening_map = {}  # account_id -> balance
        account_info = {}
        for row in opening_rows:
            aid = row["account_id"]
            opening_map[aid] = float(row["total_debit"]) - float(row["total_credit"])
            account_info[aid] = {"account_code": row["account_code"], "account_name": row["account_name"]}

        # --- Period entries query ---
        period_conditions = [
            "je.state = 'Posted'",
            "a.type IN ('Receivable', 'Payable')",
            "je.date >= $1",
            "je.date <= $2",
            f"jel.contact_id = $3",
        ]
        period_params = [self.date_from, self.date_to, contact_id]
        pidx = 4

        if company_id:
            period_conditions.append(f"je.company_id = ${pidx}")
            period_params.append(company_id)
            pidx += 1

        period_where = " AND ".join(period_conditions)
        period_query = f"""
            SELECT
                jel.id as line_id,
                jel.account_id,
                a.code as account_code,
                a.name as account_name,
                je.date as entry_date,
                jel.label,
                jel.debit,
                jel.credit
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN account a ON a.id = jel.account_id
            WHERE {period_where}
            ORDER BY a.code, je.date, jel.id
        """
        period_rows = await env.execute_sql(period_query, *period_params)

        # Update account info from period rows
        for row in period_rows:
            account_info[row["account_id"]] = {
                "account_code": row["account_code"],
                "account_name": row["account_name"],
            }

        # Group period entries by account_id
        period_lines = defaultdict(list)
        for row in period_rows:
            period_lines[row["account_id"]].append(
                {
                    "date": row["entry_date"].isoformat() if row["entry_date"] else "",
                    "label": row["label"] or "",
                    "debit": float(row["debit"] or 0),
                    "credit": float(row["credit"] or 0),
                }
            )

        # Collect all account IDs
        all_account_ids = set(opening_map.keys()) | set(period_lines.keys())

        # Build account list sorted by code
        account_list = []
        for aid in sorted(
            all_account_ids,
            key=lambda a: account_info.get(a, {}).get("account_code", ""),
        ):
            opening = opening_map.get(aid, 0)
            entries = period_lines.get(aid, [])

            period_debit = sum(e["debit"] for e in entries)
            period_credit = sum(e["credit"] for e in entries)

            # Compute running balances
            running = opening
            for entry in entries:
                running += entry["debit"] - entry["credit"]
                entry["balance"] = running

            ainfo = account_info.get(aid, {"account_code": "", "account_name": ""})
            account_list.append(
                {
                    "account_code": ainfo["account_code"],
                    "account_name": ainfo["account_name"],
                    "opening_balance": opening,
                    "entries": entries,
                    "period_debit": period_debit,
                    "period_credit": period_credit,
                    "closing_balance": opening + period_debit - period_credit,
                }
            )

        return {
            "date_from": self.date_from.isoformat(),
            "date_to": self.date_to.isoformat(),
            "company_name": self.company.name if self.company else "All Companies",
            "contact_name": self.contact.name if self.contact else "",
            "accounts": account_list,
        }


class CashFlowStatementWizard(Model):
    """
    Cash Flow Statement - IAS 7 compliant (Indirect Method).

    Sections:
    - Operating Activities: Net profit + depreciation adjustments + working capital changes
    - Investing Activities: Changes in fixed/non-current assets
    - Financing Activities: Changes in equity + non-current liabilities
    """

    _verbose_name = "Cash Flow Statement"
    _transient = True

    date_from = Date(
        description="From Date",
        required=True,
        default=lambda self: date.today().replace(month=1, day=1),
    )
    date_to = Date(
        description="To Date",
        required=True,
        default=lambda self: date.today(),
    )
    company = ManyToOne(
        "Company",
        related_name="cash_flow_wizards",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )
    comparison = Selection(
        choices=["None", "Previous Period", "Previous Year"],
        default="None",
        description="Comparison",
    )

    async def action_generate_report(self):
        """Generate the Cash Flow Statement PDF report."""
        data = await self._get_report_data()

        # Comparison mode
        if self.comparison and self.comparison != "None":
            if self.comparison == "Previous Period":
                duration = (self.date_to - self.date_from).days + 1
                prev_to = self.date_from - timedelta(days=1)
                prev_from = prev_to - timedelta(days=duration - 1)
            else:  # previous_year
                prev_from = _safe_replace_year(self.date_from, self.date_from.year - 1)
                prev_to = _safe_replace_year(self.date_to, self.date_to.year - 1)

            CF = get_model("CashFlowStatementWizard")
            comp_wizard = await CF.new(
                {
                    "date_from": prev_from,
                    "date_to": prev_to,
                    "company": self.company.id if self.company else None,
                }
            )
            prev_data = await comp_wizard._get_report_data()

            for k in [
                "net_profit",
                "total_depreciation",
                "total_working_capital_changes",
                "cash_from_operations",
                "cash_from_investing",
                "cash_from_financing",
                "net_change_in_cash",
                "opening_cash_balance",
                "closing_cash_balance",
            ]:
                data[f"prev_{k}"] = prev_data.get(k, 0)

            data["has_comparison"] = True
            data["comparison_label"] = f"{prev_from} to {prev_to}"

        report_action = await get_model("ReportAction").filter(identifier="cash_flow_statement_report").first()

        if not report_action:
            raise UserError("Cash Flow Statement report template not found")

        return {
            "type": "report",
            "report_id": report_action.id,
            "model": "CashFlowStatementWizard",
            "report_data": data,
        }

    async def _get_report_data(self):
        """
        Calculate cash flow statement using the indirect method.

        Uses period movements grouped by account type to derive:
        - Net profit from P&L accounts
        - Depreciation adjustments
        - Working capital changes from BS current accounts
        - Investing flows from fixed/non-current asset accounts
        - Financing flows from equity/non-current liability accounts
        """
        await self.fetch_related("company")

        env = env_ctx.get()
        company_id = self.company.id if self.company else None

        company_clause = "AND je.company_id = $3" if company_id else ""
        params = [self.date_from, self.date_to]
        if company_id:
            params.append(company_id)

        # Period movements grouped by account type
        query = f"""
            SELECT
                a.type as account_type,
                a.code as account_code,
                a.name as account_name,
                COALESCE(SUM(jel.debit), 0) as period_debit,
                COALESCE(SUM(jel.credit), 0) as period_credit
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN account a ON a.id = jel.account_id
            WHERE je.state = 'Posted'
              AND je.date >= $1
              AND je.date <= $2
              {company_clause}
            GROUP BY a.type, a.code, a.name
            ORDER BY a.type, a.code
        """
        rows = await env.execute_sql(query, *params)

        # Opening cash balance
        cash_params = [self.date_from]
        cash_company_clause = "AND je.company_id = $2" if company_id else ""
        if company_id:
            cash_params.append(company_id)

        cash_query = f"""
            SELECT COALESCE(SUM(jel.debit - jel.credit), 0) as opening_cash
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN account a ON a.id = jel.account_id
            WHERE je.state = 'Posted'
              AND je.date < $1
              AND a.type = 'Bank and Cash'
              {cash_company_clause}
        """
        cash_rows = await env.execute_sql(cash_query, *cash_params)
        opening_cash = float(cash_rows[0]["opening_cash"]) if cash_rows else 0

        # Categorize movements
        pl_income_types = {"Income", "Other Income"}
        pl_expense_types = {"Cost of Revenue", "Expense", "Finance Cost"}
        working_capital_asset_types = {"Receivable", "Current Assets", "Prepayments"}
        working_capital_liability_types = {"Payable", "Current Liability", "Credit Card"}
        investing_types = {"Fixed Assets", "Non-Current Assets"}
        financing_types = {"Equity", "Current Year Earnings", "Non-Current Liability"}

        net_profit = 0
        depreciation_items = []
        total_depreciation = 0
        wc_by_type = defaultdict(float)
        inv_by_type = defaultdict(float)
        fin_by_type = defaultdict(float)
        cash_change = 0

        for row in rows:
            atype = row["account_type"]
            debit = float(row["period_debit"])
            credit = float(row["period_credit"])

            if atype in pl_income_types:
                net_profit += credit - debit
            elif atype in pl_expense_types:
                net_profit -= debit - credit
            elif atype == "Depreciation":
                dep_amount = debit - credit
                net_profit -= dep_amount
                total_depreciation += dep_amount
                depreciation_items.append(
                    {
                        "account_code": row["account_code"],
                        "account_name": row["account_name"],
                        "amount": dep_amount,
                    }
                )
            elif atype in working_capital_asset_types:
                wc_by_type[atype] += -(debit - credit)
            elif atype in working_capital_liability_types:
                wc_by_type[atype] += credit - debit
            elif atype in investing_types:
                inv_by_type[atype] += -(debit - credit)
            elif atype in financing_types:
                fin_by_type[atype] += credit - debit
            elif atype == "Bank and Cash":
                cash_change += debit - credit

        # Build working capital items
        wc_labels = {
            "Receivable": "Decrease/(Increase) in Receivables",
            "Current Assets": "Decrease/(Increase) in Other Current Assets",
            "Prepayments": "Decrease/(Increase) in Prepayments",
            "Payable": "Increase/(Decrease) in Payables",
            "Current Liability": "Increase/(Decrease) in Other Current Liabilities",
            "Credit Card": "Increase/(Decrease) in Credit Card Balances",
        }
        working_capital_items = []
        total_working_capital = 0
        for atype in ["Receivable", "Current Assets", "Prepayments", "Payable", "Current Liability", "Credit Card"]:
            if atype in wc_by_type:
                working_capital_items.append(
                    {
                        "label": wc_labels[atype],
                        "amount": wc_by_type[atype],
                    }
                )
                total_working_capital += wc_by_type[atype]

        # Build investing items
        inv_labels = {
            "Fixed Assets": "Purchase/Sale of Fixed Assets",
            "Non-Current Assets": "Purchase/Sale of Non-Current Assets",
        }
        investing_items = []
        total_investing = 0
        for atype in ["Fixed Assets", "Non-Current Assets"]:
            if atype in inv_by_type:
                investing_items.append(
                    {
                        "label": inv_labels[atype],
                        "amount": inv_by_type[atype],
                    }
                )
                total_investing += inv_by_type[atype]

        # Build financing items
        fin_labels = {
            "Equity": "Proceeds from/(Repayment of) Equity",
            "Current Year Earnings": "Current Year Earnings Adjustments",
            "Non-Current Liability": "Proceeds from/(Repayment of) Long-Term Debt",
        }
        financing_items = []
        total_financing = 0
        for atype in ["Equity", "Current Year Earnings", "Non-Current Liability"]:
            if atype in fin_by_type:
                financing_items.append(
                    {
                        "label": fin_labels[atype],
                        "amount": fin_by_type[atype],
                    }
                )
                total_financing += fin_by_type[atype]

        cash_from_operations = net_profit + total_depreciation + total_working_capital
        net_change = cash_from_operations + total_investing + total_financing
        closing_cash = opening_cash + cash_change

        return {
            "date_from": self.date_from.isoformat(),
            "date_to": self.date_to.isoformat(),
            "company_name": self.company.name if self.company else "All Companies",
            # Operating Activities
            "net_profit": net_profit,
            "depreciation_items": depreciation_items,
            "total_depreciation": total_depreciation,
            "working_capital_items": working_capital_items,
            "total_working_capital_changes": total_working_capital,
            "cash_from_operations": cash_from_operations,
            # Investing Activities
            "investing_items": investing_items,
            "cash_from_investing": total_investing,
            # Financing Activities
            "financing_items": financing_items,
            "cash_from_financing": total_financing,
            # Summary
            "net_change_in_cash": net_change,
            "opening_cash_balance": opening_cash,
            "closing_cash_balance": closing_cash,
        }


class TaxReturnWizard(Model):
    """
    Tax Return (VAT/GST) Report — net tax position for a period.

    Aggregates posted tax journal lines by the tax that produced them, using the
    `tax`/`tax_base` linkage written at posting time. Output tax (collected on
    sales) and input tax (paid on purchases) are split by the journal type, and
    the net tax payable to the authority is output − input.

    All amounts are in COMPANY BASE CURRENCY (from debit/credit/tax_base), so the
    figures sum correctly across multi-currency documents — which is also the
    basis a return is filed in.

    Country-specific statutory box layouts (e.g. UK VAT100 boxes, GSTR-1) are a
    further layer on top of this generic position; they would tag each tax to a
    report box. This report is country-agnostic and works for any tax setup.
    """

    _verbose_name = "Tax Return Report"
    _transient = True

    date_from = Date(
        description="From Date",
        required=True,
        default=lambda self: date.today().replace(month=1, day=1),
    )
    date_to = Date(
        description="To Date",
        required=True,
        default=lambda self: date.today(),
    )
    company = ManyToOne(
        "Company",
        related_name="tax_return_wizards",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    async def action_generate_report(self):
        """Generate the Tax Return PDF report."""
        data = await self._get_report_data()

        report_action = await get_model("ReportAction").filter(identifier="tax_return_report").first()

        if not report_action:
            raise UserError("Tax Return report template not found")

        return {
            "type": "report",
            "report_id": report_action.id,
            "model": "TaxReturnWizard",
            "report_data": data,
        }

    async def compute_box_report(self, localization_id):
        """Aggregate the period's posted tax lines into a fiscal localization's
        statutory return boxes (e.g. UK VAT100). Leaf boxes sum the magnitudes of
        mapped tax amounts / taxable bases; derived boxes evaluate their formula over
        already-computed boxes. `localization_id` is the l10n_* Module selected for the
        company (its `fiscal_localization` config). Returns an ordered list of
        {code, name, value}; empty if the localization has no boxes configured."""
        TaxReportBox = get_model("TaxReportBox")
        Tax = get_model("Tax")

        if not localization_id:
            return []
        boxes = await TaxReportBox.filter(localization=localization_id).order_by("sequence ASC").all()
        if not boxes:
            return []

        await self.fetch_related("company")
        env = env_ctx.get()
        company_id = self.company.id if self.company else None

        company_clause = "AND je.company_id = $3" if company_id else ""
        params = [self.date_from, self.date_to]
        if company_id:
            params.append(company_id)

        query = f"""
            SELECT t.id as tax_id,
                   COALESCE(SUM(jel.tax_base), 0) as base,
                   COALESCE(SUM(jel.credit), 0)   as credit,
                   COALESCE(SUM(jel.debit), 0)    as debit
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN tax t ON t.id = jel.tax_id
            WHERE je.state = 'Posted' AND jel.tax_id IS NOT NULL
              AND je.date >= $1 AND je.date <= $2 {company_clause}
            GROUP BY t.id
        """
        rows = await env.execute_sql(query, *params)

        taxes = {t.id: t for t in await Tax.filter().prefetch_related("tax_box", "base_box").all()}
        # Match by box IDENTITY, not code: in a multi-jurisdiction DB two countries
        # may reuse the same box code (both have a "Box 1"), so only taxes mapped to
        # THIS country's boxes may contribute.
        box_ids = {b.id for b in boxes}
        values = {b.code: 0.0 for b in boxes}
        for row in rows:
            tax = taxes.get(row["tax_id"])
            if not tax:
                continue
            tax_amount = abs(float(row["credit"]) - float(row["debit"]))
            base = abs(float(row["base"]))
            if tax.tax_box and tax.tax_box.id in box_ids:
                values[tax.tax_box.code] += tax_amount
            if tax.base_box and tax.base_box.id in box_ids:
                values[tax.base_box.code] += base

        # Evaluate formula (derived) boxes in sequence order; they reference earlier
        # boxes as B<code>.
        result = []
        for box in boxes:
            if box.formula:
                # Box formulas reference earlier boxes as B<code>; evaluated by the
                # sandboxed AST evaluator (no eval, no builtins, no attribute access).
                ns = {f"B{code}": round(val, 2) for code, val in values.items()}
                try:
                    values[box.code] = round(float(safe_eval(box.formula, ns)), 2)
                except Exception:
                    values[box.code] = 0.0
            result.append({"code": box.code, "name": box.name, "value": round(values[box.code], 2)})
        return result

    async def _get_report_data(self):
        """Aggregate posted tax lines by tax and journal type for the period.

        Output (Sale journals) vs input (Purchase journals) are bucketed; any
        tax lines on other journals are surfaced as adjustments rather than
        silently dropped. Net payable nets credits against debits across all tax
        lines (output increases the liability via credit, input reduces it via
        debit).
        """
        await self.fetch_related("company")
        env = env_ctx.get()
        company_id = self.company.id if self.company else None

        company_clause = "AND je.company_id = $3" if company_id else ""
        params = [self.date_from, self.date_to]
        if company_id:
            params.append(company_id)

        query = f"""
            SELECT
                t.id   as tax_id,
                t.name as tax_name,
                t.rate as tax_rate,
                j.type as journal_type,
                COALESCE(SUM(jel.tax_base), 0) as base,
                COALESCE(SUM(jel.credit), 0)   as credit,
                COALESCE(SUM(jel.debit), 0)    as debit
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN journal j ON j.id = je.journal_id
            JOIN tax t ON t.id = jel.tax_id
            WHERE je.state = 'Posted'
              AND jel.tax_id IS NOT NULL
              AND je.date >= $1 AND je.date <= $2
              {company_clause}
            GROUP BY t.id, t.name, t.rate, j.type
            ORDER BY j.type, t.name
        """
        rows = await env.execute_sql(query, *params)

        output_lines, input_lines, other_lines = [], [], []
        total_output_base = total_output_tax = 0.0
        total_input_base = total_input_tax = 0.0
        total_other_tax = 0.0

        for row in rows:
            base = float(row["base"])
            credit = float(row["credit"])
            debit = float(row["debit"])
            jtype = row["journal_type"]

            if jtype == "Sale":
                tax_amount = credit - debit  # collected (liability ↑)
                output_lines.append(
                    {
                        "tax_name": row["tax_name"],
                        "rate": float(row["tax_rate"]),
                        "base": base,
                        "tax_amount": tax_amount,
                    }
                )
                total_output_base += base
                total_output_tax += tax_amount
            elif jtype == "Purchase":
                tax_amount = debit - credit  # reclaimable (liability ↓)
                input_lines.append(
                    {
                        "tax_name": row["tax_name"],
                        "rate": float(row["tax_rate"]),
                        "base": base,
                        "tax_amount": tax_amount,
                    }
                )
                total_input_base += base
                total_input_tax += tax_amount
            else:
                tax_amount = credit - debit
                other_lines.append(
                    {
                        "tax_name": row["tax_name"],
                        "rate": float(row["tax_rate"]),
                        "base": base,
                        "tax_amount": tax_amount,
                        "journal_type": jtype,
                    }
                )
                total_other_tax += tax_amount

        net_tax_payable = total_output_tax - total_input_tax + total_other_tax

        # Informational: is the period already locked for tax edits?
        tax_lock_date = None
        if company_id:
            tax_lock_date = await get_app_config("tax_lock_date", company_id)

        # Statutory return boxes (e.g. UK VAT100) for the fiscal localization the
        # company uses — its `fiscal_localization` config (the CoA/tax package,
        # mirroring the company's fiscal-localization / chart-template selection). A localization module sets this
        # on install (post_install hook) and the Settings flow sets it per-company, so
        # both install paths populate it; get_value falls back to the global default.
        # Localization-agnostic when none is set or it has no box layout.
        statutory_boxes = []
        statutory_label = None
        if company_id:
            CompanyConfig = get_model("CompanyConfig")
            localization_id = await CompanyConfig.get_value("fiscal_localization", company_id)
            statutory_boxes = await self.compute_box_report(localization_id)
            if statutory_boxes:
                Module = get_model("Module")
                module = await Module.filter(id=localization_id).first()
                statutory_label = module.name if module else None

        return {
            "statutory_label": statutory_label,
            "statutory_boxes": statutory_boxes,
            "date_from": self.date_from.isoformat(),
            "date_to": self.date_to.isoformat(),
            "company_name": self.company.name if self.company else "All Companies",
            "output_lines": output_lines,
            "input_lines": input_lines,
            "other_lines": other_lines,
            "total_output_base": total_output_base,
            "total_output_tax": total_output_tax,
            "total_input_base": total_input_base,
            "total_input_tax": total_input_tax,
            "total_other_tax": total_other_tax,
            "net_tax_payable": net_tax_payable,
            "tax_lock_date": tax_lock_date.isoformat() if tax_lock_date else None,
            "period_locked": bool(tax_lock_date and self.date_to <= tax_lock_date),
        }
