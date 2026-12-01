# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from datetime import timedelta


# ---------------------------------------------------------------------------
# Tree-building helpers
# ---------------------------------------------------------------------------


def _drill_down_filter(account_id, date_filter, company_id):
    """Build Q filter string for drill-down to journal entry lines. Keyed on the account's
    id: the code a report shows is the company's own, which the account's stored code need
    not be. A row with no account (retained earnings) has nothing to drill into."""
    if not account_id:
        return None
    parts = [f"Q(account__id={int(account_id)})", "Q(entry__state='Posted')"]
    if date_filter:
        parts.append(date_filter)
    if company_id:
        parts.append(f"Q(entry__company__id={company_id})")
    return " & ".join(parts)


def _account_node(account, date_filter, company_id, amount_key="balance"):
    """Build an account leaf node."""
    return {
        "type": "account",
        "label": " ".join(filter(None, [account["account_code"], account["account_name"]])),
        "amount": account.get(amount_key, 0),
        "drill_down": _drill_down_filter(account.get("account_id"), date_filter, company_id),
    }


def _section_node(label, accounts, total, date_filter, company_id, amount_key="balance"):
    """Build a section node with account children."""
    return {
        "type": "section",
        "label": label,
        "amount": total,
        "show_total": True,
        "children": [_account_node(a, date_filter, company_id, amount_key) for a in (accounts or [])],
    }


# ---------------------------------------------------------------------------
# Report builders — one per report type
# ---------------------------------------------------------------------------


def _build_balance_sheet(data, company_id):
    df = f"Q(entry__date__lte='{data['as_of_date']}')"
    return {
        "title": "Balance Sheet",
        "company_name": data.get("company_name"),
        "date_mode": "As of Date",
        "as_of_date": data["as_of_date"],
        "format": "Tree",
        "balanced": data.get("is_balanced"),
        "sections": [
            {
                "type": "section",
                "label": "Assets",
                "amount": data.get("total_assets", 0),
                "show_total": True,
                "children": [
                    _section_node(
                        "Current Assets",
                        data.get("current_asset_accounts"),
                        data.get("total_current_assets"),
                        df,
                        company_id,
                    ),
                    _section_node(
                        "Non-Current Assets",
                        data.get("non_current_asset_accounts"),
                        data.get("total_non_current_assets"),
                        df,
                        company_id,
                    ),
                ],
            },
            {
                "type": "section",
                "label": "Liabilities",
                "amount": data.get("total_liabilities", 0),
                "show_total": True,
                "children": [
                    _section_node(
                        "Current Liabilities",
                        data.get("current_liability_accounts"),
                        data.get("total_current_liabilities"),
                        df,
                        company_id,
                    ),
                    _section_node(
                        "Non-Current Liabilities",
                        data.get("non_current_liability_accounts"),
                        data.get("total_non_current_liabilities"),
                        df,
                        company_id,
                    ),
                ],
            },
            {
                "type": "section",
                "label": "Equity",
                "amount": data.get("total_equity", 0),
                "show_total": True,
                "children": [
                    _section_node("Equity Accounts", data.get("equity_accounts"), None, df, company_id),
                    {"type": "account", "label": "Retained Earnings", "amount": data.get("retained_earnings", 0)},
                ],
            },
            {
                "type": "summary",
                "label": "Total Liabilities & Equity",
                "amount": data.get("total_liabilities_equity", 0),
            },
        ],
    }


def _build_profit_loss(data, company_id):
    df = f"Q(entry__date__gte='{data['date_from']}') & Q(entry__date__lte='{data['date_to']}')"
    return {
        "title": "Profit & Loss",
        "company_name": data.get("company_name"),
        "date_mode": "Date Range",
        "date_from": data["date_from"],
        "date_to": data["date_to"],
        "format": "Tree",
        "sections": [
            _section_node("Revenue", data.get("revenue_accounts"), data.get("total_revenue"), df, company_id, "amount"),
            _section_node(
                "Cost of Sales",
                data.get("cost_of_sales_accounts"),
                data.get("total_cost_of_sales"),
                df,
                company_id,
                "amount",
            ),
            {"type": "subtotal", "label": "Gross Profit", "amount": data.get("gross_profit", 0)},
            _section_node(
                "Operating Expenses",
                data.get("operating_expense_accounts"),
                data.get("total_operating_expenses"),
                df,
                company_id,
                "amount",
            ),
            _section_node(
                "Depreciation",
                data.get("depreciation_accounts"),
                data.get("total_depreciation"),
                df,
                company_id,
                "amount",
            ),
            {"type": "subtotal", "label": "Operating Profit", "amount": data.get("operating_profit", 0)},
            _section_node(
                "Other Income",
                data.get("other_income_accounts"),
                data.get("total_other_income"),
                df,
                company_id,
                "amount",
            ),
            _section_node(
                "Finance Costs",
                data.get("finance_cost_accounts"),
                data.get("total_finance_costs"),
                df,
                company_id,
                "amount",
            ),
            {"type": "subtotal", "label": "Profit Before Tax", "amount": data.get("profit_before_tax", 0)},
            {"type": "summary", "label": "Net Profit", "amount": data.get("net_profit", 0)},
        ],
    }


def _build_trial_balance(data, company_id):
    df = f"Q(entry__date__lte='{data['as_of_date']}')"
    return {
        "title": "Trial Balance",
        "company_name": data.get("company_name"),
        "date_mode": "As of Date",
        "as_of_date": data["as_of_date"],
        "format": "Table",
        "columns": [
            {"key": "label", "label": "Account"},
            {"key": "debit", "label": "Debit", "numeric": True},
            {"key": "credit", "label": "Credit", "numeric": True},
        ],
        "rows": [
            {
                "label": " ".join(filter(None, [a["account_code"], a["account_name"]])),
                "values": {"debit": a["debit"], "credit": a["credit"]},
                "drill_down": _drill_down_filter(a.get("account_id"), df, company_id),
            }
            for a in (data.get("accounts") or [])
        ],
        "totals": {
            "label": "Total",
            "values": {"debit": data.get("total_debit", 0), "credit": data.get("total_credit", 0)},
        },
    }


def _build_general_ledger(data, company_id):
    return {
        "title": "General Ledger",
        "company_name": data.get("company_name"),
        "date_mode": "Date Range",
        "date_from": data["date_from"],
        "date_to": data["date_to"],
        "format": "Ledger",
        "columns": [
            {"key": "date", "label": "Date"},
            {"key": "label", "label": "Reference"},
            {"key": "contact", "label": "Contact"},
            {"key": "debit", "label": "Debit", "numeric": True},
            {"key": "credit", "label": "Credit", "numeric": True},
            {"key": "balance", "label": "Balance", "numeric": True},
        ],
        "accounts": [
            {
                "label": " ".join(filter(None, [acct["account_code"], acct["account_name"]])),
                "opening_balance": acct.get("opening_balance", 0),
                "closing_balance": acct.get("closing_balance", 0),
                "lines": acct.get("entries") or [],
            }
            for acct in (data.get("accounts") or [])
        ],
    }


def _build_aged_report(data, title, company_id):
    bucket_names = data.get("bucket_names") or []
    bucket_totals = data.get("bucket_totals") or {}
    return {
        "title": title,
        "company_name": data.get("company_name"),
        "date_mode": "As of Date",
        "as_of_date": data["as_of_date"],
        "format": "Table",
        "columns": [
            {"key": "label", "label": "Contact"},
        ]
        + [{"key": name, "label": name, "numeric": True} for name in bucket_names]
        + [
            {"key": "total", "label": "Total", "numeric": True},
        ],
        "rows": [
            {
                "label": c["contact_name"],
                "values": {
                    **{name: (c.get("buckets") or {}).get(name, 0) for name in bucket_names},
                    "total": c.get("total", 0),
                },
            }
            for c in (data.get("contacts") or [])
        ],
        "totals": {
            "label": "Total",
            "values": {
                **{name: bucket_totals.get(name, 0) for name in bucket_names},
                "total": data.get("grand_total", 0),
            },
        },
    }


def _build_ledger_report(data, company_id):
    """Build ledger-format structure for Ledger report (single contact)."""
    contact_name = data.get("contact_name", "")
    title = f"Ledger \u2014 {contact_name}" if contact_name else "Ledger"
    return {
        "title": title,
        "company_name": data.get("company_name"),
        "date_mode": "Date Range",
        "date_from": data["date_from"],
        "date_to": data["date_to"],
        "format": "Ledger",
        "columns": [
            {"key": "date", "label": "Date"},
            {"key": "label", "label": "Reference"},
            {"key": "debit", "label": "Debit", "numeric": True},
            {"key": "credit", "label": "Credit", "numeric": True},
            {"key": "balance", "label": "Balance", "numeric": True},
        ],
        "accounts": [
            {
                "label": " ".join(filter(None, [acct["account_code"], acct["account_name"]])),
                "opening_balance": acct.get("opening_balance", 0),
                "closing_balance": acct.get("closing_balance", 0),
                "lines": acct.get("entries") or [],
            }
            for acct in (data.get("accounts") or [])
        ],
    }


def _build_cash_flow(data, company_id):
    """Build tree-format structure for Cash Flow Statement (IAS 7 indirect method)."""
    depreciation_children = [
        {"type": "account", "label": f"{item['account_code']} {item['account_name']}", "amount": item["amount"]}
        for item in (data.get("depreciation_items") or [])
    ]
    if not depreciation_children and data.get("total_depreciation", 0):
        depreciation_children = [
            {"type": "account", "label": "Depreciation & Amortization", "amount": data["total_depreciation"]}
        ]
    # A disposal's gain or loss is backed out of profit; its proceeds are in investing.
    if data.get("disposal_gain_loss", 0):
        depreciation_children.append(
            {"type": "account", "label": "(Gain)/Loss on Disposal of Assets", "amount": data["disposal_gain_loss"]}
        )

    working_capital_children = [
        {"type": "account", "label": item["label"], "amount": item["amount"]}
        for item in (data.get("working_capital_items") or [])
    ]

    operating_children = [
        {"type": "account", "label": "Net Profit", "amount": data.get("net_profit", 0)},
    ]
    if depreciation_children:
        operating_children.append(
            {
                "type": "section",
                "label": "Adjustments for Non-Cash Items",
                "amount": data.get("total_non_cash_adjustments", 0),
                "children": depreciation_children,
            }
        )
    if working_capital_children:
        operating_children.append(
            {
                "type": "section",
                "label": "Changes in Working Capital",
                "amount": data.get("total_working_capital_changes", 0),
                "children": working_capital_children,
            }
        )

    return {
        "title": "Cash Flow Statement",
        "company_name": data.get("company_name"),
        "date_mode": "Date Range",
        "date_from": data["date_from"],
        "date_to": data["date_to"],
        "format": "Tree",
        "sections": [
            {
                "type": "section",
                "label": "Operating Activities",
                "amount": data.get("cash_from_operations", 0),
                "show_total": True,
                "children": operating_children,
            },
            {
                "type": "section",
                "label": "Investing Activities",
                "amount": data.get("cash_from_investing", 0),
                "show_total": True,
                "children": [
                    {"type": "account", "label": item["label"], "amount": item["amount"]}
                    for item in (data.get("investing_items") or [])
                ],
            },
            {
                "type": "section",
                "label": "Financing Activities",
                "amount": data.get("cash_from_financing", 0),
                "show_total": True,
                "children": [
                    {"type": "account", "label": item["label"], "amount": item["amount"]}
                    for item in (data.get("financing_items") or [])
                ],
            },
            {"type": "subtotal", "label": "Net Change in Cash", "amount": data.get("net_change_in_cash", 0)},
            {"type": "account", "label": "Opening Cash Balance", "amount": data.get("opening_cash_balance", 0)},
            {"type": "summary", "label": "Closing Cash Balance", "amount": data.get("closing_cash_balance", 0)},
        ],
    }


def _build_tax_return(data, company_id):
    """Tax Return — Output tax, Input tax, and Net payable, two columns
    (Taxable Base, Tax Amount). Uses the flat 'table' format with labelled
    section/subtotal rows; the net is the bottom totals row."""
    columns = [
        {"key": "label", "label": "Tax"},
        {"key": "base", "label": "Taxable Base", "numeric": True},
        {"key": "tax", "label": "Tax Amount", "numeric": True},
    ]
    rows = []

    def _add_group(header, lines, subtotal_label, base_total, tax_total, with_jtype=False):
        rows.append({"label": header, "values": {}})
        for ln in lines or []:
            suffix = f" — {ln.get('journal_type', '')}" if with_jtype else ""
            rows.append(
                {
                    "label": f"   {ln['tax_name']} ({ln['rate']:g}%){suffix}",
                    "values": {"base": ln["base"], "tax": ln["tax_amount"]},
                }
            )
        subtotal_values = {"tax": tax_total}
        if base_total is not None:
            subtotal_values["base"] = base_total
        rows.append({"label": subtotal_label, "values": subtotal_values})

    _add_group(
        "Output Tax (Sales)",
        data.get("output_lines"),
        "Total Output Tax",
        data.get("total_output_base", 0),
        data.get("total_output_tax", 0),
    )
    _add_group(
        "Input Tax (Purchases)",
        data.get("input_lines"),
        "Total Input Tax",
        data.get("total_input_base", 0),
        data.get("total_input_tax", 0),
    )
    # Tax lines posted on non-Sale/Purchase journals (rare) — surfaced, not dropped.
    if data.get("other_lines"):
        _add_group(
            "Other Adjustments",
            data.get("other_lines"),
            "Total Other Adjustments",
            None,
            data.get("total_other_tax", 0),
            with_jtype=True,
        )

    # Statutory return-box layout (e.g. UK VAT100), when the company's selected fiscal
    # localization has one. Single-amount column, so each box's value sits under "Tax Amount".
    statutory_boxes = data.get("statutory_boxes") or []
    if statutory_boxes:
        rows.append(
            {
                "label": t("Statutory Return — {name}", name=data.get("statutory_label")),
                "values": {},
            }
        )
        for box in statutory_boxes:
            rows.append(
                {
                    "label": "   " + t("Box {code} — {name}", code=box["code"], name=box["name"]),
                    "values": {"tax": box["value"]},
                }
            )

    title = "Tax Return — period locked" if data.get("period_locked") else "Tax Return"
    return {
        "title": title,
        "company_name": data.get("company_name"),
        "date_mode": "Date Range",
        "date_from": data["date_from"],
        "date_to": data["date_to"],
        "format": "Table",
        "columns": columns,
        "rows": rows,
        "totals": {
            "label": "Net Tax Payable",
            "values": {"tax": data.get("net_tax_payable", 0)},
        },
    }


def _build_ec_sales_list(data, company_id):
    """EC Sales List — one row per customer VAT number, goods and services side by side
    (what the recapitulative statement asks for per customer), totals at the foot."""
    columns = [
        {"key": "label", "label": "Customer"},
        {"key": "goods", "label": "Goods", "numeric": True},
        {"key": "services", "label": "Services", "numeric": True},
    ]
    by_number = {}
    for line in data.get("lines") or []:
        key = line["vat_number"] or line["customer"]
        row = by_number.setdefault(key, {
            "label": t("{vat_number} — {customer}", vat_number=line["vat_number"] or t("No VAT number"),
                       customer=line["customer"]),
            "values": {"goods": 0.0, "services": 0.0},
        })
        row["values"]["goods" if line["kind"] == "Goods" else "services"] += line["amount"]
    rows = list(by_number.values())
    missing = data.get("missing_vat_numbers") or []
    if missing:
        rows.append({
            "label": t_plural(
                "{count} customer has no VAT number — add it before filing: {customers}",
                "{count} customers have no VAT number — add them before filing: {customers}",
                count=len(missing), customers=summarize_list(missing),
            ),
            "values": {},
        })
    return {
        "title": "EC Sales List",
        "company_name": data.get("company_name"),
        "date_mode": "Date Range",
        "date_from": data["date_from"],
        "date_to": data["date_to"],
        "format": "Table",
        "columns": columns,
        "rows": rows,
        "totals": {
            "label": "Total",
            "values": {"goods": data.get("total_goods", 0), "services": data.get("total_services", 0)},
        },
    }


_report_builders = {
    "Balance Sheet": lambda data, cid: _build_balance_sheet(data, cid),
    "Profit & Loss": lambda data, cid: _build_profit_loss(data, cid),
    "Trial Balance": lambda data, cid: _build_trial_balance(data, cid),
    "General Ledger": lambda data, cid: _build_general_ledger(data, cid),
    "Aged Receivables": lambda data, cid: _build_aged_report(data, "Aged Receivables", cid),
    "Aged Payables": lambda data, cid: _build_aged_report(data, "Aged Payables", cid),
    "Ledger": lambda data, cid: _build_ledger_report(data, cid),
    "Cash Flow": lambda data, cid: _build_cash_flow(data, cid),
    "Tax Return": lambda data, cid: _build_tax_return(data, cid),
    "EC Sales List": lambda data, cid: _build_ec_sales_list(data, cid),
}


# ---------------------------------------------------------------------------
# Comparison helpers
# ---------------------------------------------------------------------------


def _safe_replace_year(d, year):
    """Replace year handling Feb 29 → Feb 28 for non-leap years."""
    try:
        return d.replace(year=year)
    except ValueError:
        return d.replace(year=year, day=28)


async def _fiscal_year_start_today():
    """First day of the current fiscal year for the company acted for — a report's natural
    "year to date" start (`Configuration.fiscal_year`), never a 1 January of its own."""
    start, _end = await get_model("Configuration").fiscal_year(await company_today())
    return start


def _compute_comparison_dates(report_type, comparison, fiscal_start=None, **kwargs):
    """
    Compute comparison period dates.
    Returns dict with shifted date keys, or None if comparison is 'none'.

    A Balance Sheet's "Previous Period" is the close of the previous FISCAL year, so the
    caller passes `fiscal_start` — the first day of the fiscal year containing the as-of
    date (`Configuration.fiscal_year`). It used to be the previous 31 December for every
    company, which compared a March-year-end company against a date in the middle of its year.
    """
    if not comparison or comparison == "None":
        return None

    if report_type in ("Profit & Loss", "Cash Flow"):
        d_from, d_to = kwargs["date_from"], kwargs["date_to"]
        if comparison == "Previous Period":
            duration = (d_to - d_from).days + 1
            prev_to = d_from - timedelta(days=1)
            prev_from = prev_to - timedelta(days=duration - 1)
            return {"date_from": prev_from, "date_to": prev_to}
        else:  # previous_year
            return {
                "date_from": _safe_replace_year(d_from, d_from.year - 1),
                "date_to": _safe_replace_year(d_to, d_to.year - 1),
            }

    elif report_type == "Balance Sheet":
        aod = kwargs["as_of_date"]
        if comparison == "Previous Period":
            if fiscal_start is None:
                raise InternalError("A Balance Sheet's previous-period comparison needs the fiscal year start.")
            return {"as_of_date": fiscal_start - timedelta(days=1)}
        else:  # previous_year
            return {"as_of_date": _safe_replace_year(aod, aod.year - 1)}

    return None


def _merge_comparison(current, previous):
    """
    Walk both tree structures in parallel and annotate current nodes
    with prev_amount. Mutates `current` in place.
    """
    curr_sections = current.get("sections", [])
    prev_sections = previous.get("sections", [])
    prev_by_label = {s["label"]: s for s in prev_sections}

    for curr_sec in curr_sections:
        _merge_node(curr_sec, prev_by_label.get(curr_sec["label"]))

    current["has_comparison"] = True


def _merge_node(curr, prev):
    """Recursively add prev_amount to curr node from matching prev node."""
    curr["prev_amount"] = prev.get("amount", 0) if prev else 0

    curr_children = curr.get("children")
    prev_children = prev.get("children") if prev else None

    if curr_children is not None:
        prev_child_map = {c["label"]: c for c in (prev_children or [])}
        curr_child_labels = {c["label"] for c in curr_children}

        for child in curr_children:
            _merge_node(child, prev_child_map.get(child["label"]))

        # Ghost accounts: exist in previous period only
        for pc in prev_children or []:
            if pc["label"] not in curr_child_labels:
                ghost = {**pc, "amount": 0, "prev_amount": pc.get("amount", 0)}
                if ghost.get("children"):
                    for gc in ghost["children"]:
                        gc["prev_amount"] = gc.get("amount", 0)
                        gc["amount"] = 0
                curr_children.append(ghost)


# ---------------------------------------------------------------------------
# Transient model
# ---------------------------------------------------------------------------


class FinancialReportData(Model):
    """
    Transient model for fetching financial report data.

    Dispatches to the existing invoicing report wizard _get_report_data() methods,
    reusing 100% of the SQL/computation logic. Returns a server-driven tree
    structure that the frontend DrillDownReport component renders generically.
    """

    _verbose_name = "Financial Report Data"
    _transient = True

    report_type = Selection(
        choices=[
            "Balance Sheet",
            "Profit & Loss",
            "Trial Balance",
            "General Ledger",
            "Aged Receivables",
            "Aged Payables",
            "Ledger",
            "Cash Flow",
            "Tax Return",
            "EC Sales List",
        ],
        description="Report Type",
        hint="Legacy hardcoded report. Leave blank when a configurable 'financial_report' is set.",
    )
    financial_report = ManyToOne(
        "FinancialReport",
        related_name="report_data_records",
        on_delete="SET NULL",
        description="Configurable Report",
        hint="A data-defined FinancialReport; when set, the report engine computes it.",
    )
    date_from = Date(
        description="From Date",
        default=lambda self: _fiscal_year_start_today(),
    )
    date_to = Date(
        description="To Date",
        default=lambda self: company_today(),
    )
    as_of_date = Date(
        description="As of Date",
        default=lambda self: company_today(),
    )
    company = ManyToOne(
        "Company",
        related_name="financial_report_data_records",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )
    account = ManyToOne(
        "Account",
        related_name="financial_report_data_records",
        description="Account",
        on_delete="SET NULL",
    )
    contact = ManyToOne(
        "Contact",
        related_name="financial_report_data_records",
        description="Contact",
        on_delete="SET NULL",
    )
    aging_periods = Selection(
        choices=["30/60/90/120", "30/60/90", "Monthly"],
        default="30/60/90/120",
        description="Aging Periods",
    )
    comparison = Selection(
        choices=["None", "Previous Period", "Previous Year"],
        default="None",
        description="Comparison",
    )

    @Model.client_callable
    async def action_get_data(self):
        """
        Dispatch to the appropriate invoicing wizard's _get_report_data(),
        then transform the flat data into a server-driven tree structure.
        """
        company_id = self.company_id
        account_id = self.account_id
        contact_id = self.contact_id

        # Configurable, data-defined report: run the engine and return its tree.
        #
        # The wizard dispatch below is NOT just a migration fallback — by design it
        # keeps the reports whose machinery doesn't fit the account-group balance engine:
        #   - Cash Flow (IAS 7 indirect): period MOVEMENTS categorised by account type,
        #     with working-capital sign inversion and opening/closing cash — none of
        #     which the group/formula/balance engine expresses. Stays a dedicated builder.
        #   - Trial Balance / General Ledger / Aged / Ledger: transaction listings, not
        #     account-group formula trees. Different shape entirely; stay as builders.
        # The data engine owns the statement reports (Balance Sheet, P&L) and any custom
        # or statutory variants of them.
        if self.financial_report_id:
            FinancialReport = get_model("FinancialReport")
            report = await FinancialReport.filter(id=self.financial_report_id).first()
            if not report:
                raise UserError("Financial report not found.")
            return await report.run(
                date_from=self.date_from,
                date_to=self.date_to,
                as_of_date=self.as_of_date,
                company_id=company_id,
                comparison=self.comparison,
            )

        # Built-in P&L / Balance Sheet are data-defined and reached through the SINGLE
        # curated Reports menu (which carries report_type). Resolve that to the right
        # definition for THIS company: the statutory variant matching the company's selected
        # fiscal localization (e.g. l10n_gb → the UK Companies Act P&L), else the generic
        # standard report. One menu, the company's own format, never a duplicate. Falls
        # through to the wizard builder if no standard report is seeded.
        #
        # This mirrors how the Tax Return picks its statutory boxes — keyed on the company's
        # `fiscal_localization` config (the l10n_* module), NOT an inferred country.
        # report_type is the human-readable report kind, so it routes to the matching
        # configurable FinancialReport definition directly — no snake→label mapping.
        if self.report_type in ("Profit & Loss", "Balance Sheet"):
            FinancialReport = get_model("FinancialReport")
            kind = self.report_type
            report = None
            if company_id:
                CompanyConfig = get_model("CompanyConfig")
                localization_id = await CompanyConfig.get_value("fiscal_localization", company_id)
                if localization_id:
                    report = (
                        await FinancialReport.filter(
                            report_kind=kind, is_system=True, active=True, localization=localization_id
                        )
                        .order_by("sequence ASC")
                        .first()
                    )
            if not report:
                report = (
                    await FinancialReport.filter(
                        report_kind=kind, is_system=True, active=True, localization=None
                    )
                    .order_by("sequence ASC")
                    .first()
                )
            if report:
                return await report.run(
                    date_from=self.date_from,
                    date_to=self.date_to,
                    as_of_date=self.as_of_date,
                    company_id=company_id,
                    comparison=self.comparison,
                )

        wizard_map = {
            "Balance Sheet": (
                "BalanceSheetWizard",
                {"as_of_date": self.as_of_date, "company": company_id},
            ),
            "Profit & Loss": (
                "ProfitLossWizard",
                {"date_from": self.date_from, "date_to": self.date_to, "company": company_id},
            ),
            "Trial Balance": (
                "TrialBalanceWizard",
                {"as_of_date": self.as_of_date, "company": company_id},
            ),
            "General Ledger": (
                "GeneralLedgerWizard",
                {
                    "date_from": self.date_from,
                    "date_to": self.date_to,
                    "account": account_id,
                    "company": company_id,
                },
            ),
            "Aged Receivables": (
                "AgedReceivablesWizard",
                {
                    "as_of_date": self.as_of_date,
                    "aging_periods": self.aging_periods,
                    "contact": contact_id,
                    "company": company_id,
                },
            ),
            "Aged Payables": (
                "AgedPayablesWizard",
                {
                    "as_of_date": self.as_of_date,
                    "aging_periods": self.aging_periods,
                    "contact": contact_id,
                    "company": company_id,
                },
            ),
            "Ledger": (
                "LedgerReportWizard",
                {
                    "date_from": self.date_from,
                    "date_to": self.date_to,
                    "contact": contact_id,
                    "company": company_id,
                },
            ),
            "Cash Flow": (
                "CashFlowStatementWizard",
                {
                    "date_from": self.date_from,
                    "date_to": self.date_to,
                    "company": company_id,
                },
            ),
            "Tax Return": (
                "TaxReturnWizard",
                {
                    "date_from": self.date_from,
                    "date_to": self.date_to,
                    "company": company_id,
                },
            ),
            "EC Sales List": (
                "EcSalesListWizard",
                {
                    "date_from": self.date_from,
                    "date_to": self.date_to,
                    "company": company_id,
                },
            ),
        }

        if self.report_type not in wizard_map:
            raise UserError(t("Unknown report type: {report_type}", report_type=self.report_type))

        wizard_name, params = wizard_map[self.report_type]
        WizardClass = get_model(wizard_name)
        wizard = await WizardClass.new(params)
        raw_data = await wizard._get_report_data()

        builder = _report_builders.get(self.report_type)
        result = builder(raw_data, company_id)

        # Add currency info from the company
        if company_id:
            Company = get_model("Company")
            company = await Company.filter(id=company_id).prefetch_related("currency").first()
            if company and company.currency:
                result["currency_symbol"] = company.currency.symbol or company.currency.name
                result["currency_position"] = company.currency.position or "Before"
        if "currency_symbol" not in result:
            # Fallback: try to get from user's company
            env = env_ctx.get()
            if env and env.user and env.user.default_company:
                await env.user.default_company.fetch_related("currency")
                curr = env.user.default_company.currency
                if curr:
                    result["currency_symbol"] = curr.symbol or curr.name
                    result["currency_position"] = curr.position or "Before"

        # Comparison: run the wizard again with shifted dates and merge
        if (
            self.comparison
            and self.comparison != "None"
            and self.report_type in ("Profit & Loss", "Balance Sheet", "Cash Flow")
        ):
            fiscal_start = None
            if self.report_type == "Balance Sheet":
                fiscal_start, _end = await get_model("Configuration").fiscal_year(self.as_of_date, self.company_id)
            comp_dates = _compute_comparison_dates(
                self.report_type,
                self.comparison,
                fiscal_start=fiscal_start,
                date_from=self.date_from,
                date_to=self.date_to,
                as_of_date=self.as_of_date,
            )
            if comp_dates:
                comp_params = {**params, **comp_dates}
                comp_wizard = await WizardClass.new(comp_params)
                comp_raw = await comp_wizard._get_report_data()
                comp_result = builder(comp_raw, company_id)
                _merge_comparison(result, comp_result)
                # Label for the comparison column header
                if self.report_type == "Balance Sheet":
                    result["comparison_label"] = readable_date(comp_dates["as_of_date"])
                else:
                    result["comparison_label"] = readable_date_range(
                    comp_dates["date_from"], comp_dates["date_to"]
                )

        return await self.extend_report(result)

    async def extend_report(self, result):
        """Where a module adds to a report it does not own — returns `result`, extended.

        Three optional keys reach the screen:
        - `periods`: [{label, date_from, date_to, status, color}] — named periods offered
          beside the date range (a tax authority's own return periods);
        - `actions`: [{label, model, method, record_id, icon, primary}] — toolbar buttons that
          run `method` (on the record when `record_id` is given), their result handled like
          any button's (a wizard opens, a toast shows), then the report refreshes;
        - `notice`: {title, color, text, rows: [{label, value}]} — a panel under the heading;
        - `default_period`: {date_from, date_to} — where the screen opens when the user has
          not picked dates (the next return to file, rather than the year to date).

        Override with `__inherit__ = "FinancialReportData"`, act only on the reports you
        mean (`self.report_type`), and always pass the result through `super()` — several
        modules extend one report.

        The Tax Return itself offers the company's return periods (Monthly / Quarterly /
        Yearly, from Invoicing settings) and opens on the latest one that has ended — the
        return due next. A module that knows the authority's own periods replaces them.
        """
        if self.report_type == "Tax Return" and self.company_id:
            today = await company_today(self.company_id)  # the return periods of the report's company
            periods = await get_model("Configuration").tax_return_periods(today, 8, self.company_id)
            result["periods"] = [
                {
                    "label": readable_date_range(start, end) + (" · " + t("In progress") if end >= today else ""),
                    "date_from": start.isoformat(),
                    "date_to": end.isoformat(),
                    "status": "In progress" if end >= today else "Ended",
                }
                for start, end in periods
            ]
            ended = next(((start, end) for start, end in periods if end < today), None)
            if ended:
                result["default_period"] = {"date_from": ended[0].isoformat(), "date_to": ended[1].isoformat()}
        return result
