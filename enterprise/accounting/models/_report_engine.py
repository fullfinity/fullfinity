# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Report engine — computes a FinancialReport definition into the server-driven tree
that the DrillDownReport frontend already renders.

Design: resolve every account's balance for the period in ONE query, then walk the
report's line tree (memoised recursion with cycle detection) computing each line by
its engine:

- group / accounts -> sum the matched accounts' signed balances; emit one drill-down
  account node per account.
- header           -> totals its DETAIL children (Subtotal/Total children are
                      presentational aggregates of siblings and are rendered but NOT
                      re-summed, so a nested subtotal can't double-count the section).
- formula          -> safe_eval over the referenced lines' codes (sandboxed).
- tax_tag          -> statutory tax-box value (wired in Phase 8; 0 for now).

The emitted nodes match the existing _build_* output (section / account / subtotal /
summary + drill_down), so custom reports render with no frontend changes, and the
existing period/prior-year comparison + currency tail are reused verbatim.
"""

from datetime import timedelta

from fullfinity.engine.base import as_company, env_ctx, get_model, readable_date, readable_date_range
from fullfinity.engine.utils import round_money
from fullfinity.modules.invoicing.models._ledger import (
    account_balances,
    account_row,
    accounts_by_id,
    check_books,
    posted_items,
)
from fullfinity.engine.safe_eval import safe_eval, extract_names, FormulaError

from .financial_report import _drill_down_filter, _compute_comparison_dates, _merge_comparison

_STYLE_TO_NODE = {
    "Header": "section",
    "Line": "section",
    "Subtotal": "subtotal",
    "Total": "summary",
}


def _node_type(style):
    return _STYLE_TO_NODE.get(style, "section")


def _signed(bal, sign):
    d, c = bal["debit"], bal["credit"]
    if sign == "Credit - Debit":
        return c - d
    # "Debit - Credit" and "As-is" both present the raw debit-positive GL balance.
    return d - c


async def _fetch_balances(report, date_from, date_to, as_of_date, company_id):
    """Per-account posted balances for the period (one query, all accounts)."""
    if report.date_mode == "As of Date":
        return await _fetch_balances_between(None, as_of_date, company_id)
    return await _fetch_balances_between(date_from, date_to, company_id)


async def _fetch_balances_between(lower, upper, company_id):
    """Per-account posted balances for postings dated `lower`..`upper` inclusive (`lower=None`
    from the very first posting) — read the way every accounting report reads the books
    (`invoicing._ledger`): one company, through the ORM, each account under that company's
    own code and name."""
    where = posted_items(company_id, upper, lower)
    with as_company(company_id):
        totals = await account_balances(where)
        accounts = await accounts_by_id(totals)
    balances = {}
    for account_id, (debit, credit) in totals.items():
        row = account_row(accounts[account_id])
        balances[account_id] = {
            "id": account_id,
            "code": row["account_code"],
            "name": row["account_name"],
            "type": accounts[account_id].type,
            "debit": debit,
            "credit": credit,
        }
    return balances


async def _group_account_ids(group, balances):
    """Account ids in `balances` belonging to the group: type-matched + explicit +
    the same for all descendant groups (the hierarchy rolls up).

    Descendants are gathered by walking exact `parent=` links — NOT
    `parent_path__startswith`, which behaves like a substring match here (e.g.
    '12/' matches '2/'), over-collecting unrelated groups.
    """
    if group is None:
        return []
    AccountGroup = get_model("AccountGroup")

    types = set()
    explicit_ids = set()
    seen = set()
    stack = [group]
    while stack:
        g = stack.pop()
        if g.id in seen:
            continue
        seen.add(g.id)
        for t in g.types or []:
            types.add(t)
        await g.fetch_related("accounts")
        for a in g.accounts or []:
            explicit_ids.add(a.id)
        stack.extend(await AccountGroup.filter(parent=g.id).all())

    return [aid for aid, bal in balances.items() if bal["type"] in types or aid in explicit_ids]


async def _resolve_account_ids(line, balances):
    if line.engine == "Group":
        await line.fetch_related("group")
        return await _group_account_ids(line.group, balances)
    # engine == "Accounts"
    await line.fetch_related("accounts")
    return [a.id for a in (line.accounts or []) if a.id in balances]


def _drill_date_filter(report, date_from, date_to, as_of_date):
    if report.date_mode == "As of Date":
        return f"Q(entry__date__lte='{as_of_date}')"
    return f"Q(entry__date__gte='{date_from}') & Q(entry__date__lte='{date_to}')"


async def _build_tree(report, date_from, date_to, as_of_date, company_id):
    """Compute the report's sections list (no comparison/currency — added by caller)."""
    FinancialReportLine = get_model("FinancialReportLine")
    lines = await FinancialReportLine.filter(report=report.id).order_by("sequence ASC").all()

    balances = await _fetch_balances(report, date_from, date_to, as_of_date, company_id)
    df = _drill_date_filter(report, date_from, date_to, as_of_date)
    # Every amount is stated to the company currency's own precision: a dinar has three
    # decimals, a yen none. Rounding to two dropped the fils from every line and total, so
    # a Bahraini balance sheet's two sides could differ by 0.01 while the books balanced.
    company = await get_model("Company").filter(id=company_id).prefetch_related("currency").first() if company_id else None
    currency = company.currency if company else None  # half up at its step (round_money)

    # A line may sum a part of the FISCAL timeline instead of the report's own period
    # (`FinancialReportLine.period`) — a balance sheet's current-year earnings and its
    # retained earnings. Those balances are fetched only when some line asks for them.
    by_period = {"Report Period": (balances, df)}
    report_date = as_of_date if report.date_mode == "As of Date" else date_to

    async def period_balances(line):
        period = line.period or "Report Period"
        if period not in by_period:
            fiscal_start, _end = await get_model("Configuration").fiscal_year(report_date, company_id)
            if period == "Current Fiscal Year":
                lower, upper = fiscal_start, report_date
                drill = f"Q(entry__date__gte='{lower}') & Q(entry__date__lte='{upper}')"
            else:  # Earlier Fiscal Years
                lower, upper = None, fiscal_start - timedelta(days=1)
                drill = f"Q(entry__date__lte='{upper}')"
            by_period[period] = (await _fetch_balances_between(lower, upper, company_id), drill)
        return by_period[period]

    children_map = {}
    by_code = {}
    for ln in lines:
        children_map.setdefault(ln.parent_id, []).append(ln)
        if ln.code:
            by_code[ln.code] = ln

    computed = {}
    computing = set()
    nodes = {}

    async def amount_of(line):
        if line.id in computed:
            return computed[line.id]
        if line.id in computing:
            raise FormulaError(f"Formula cycle detected at line '{line.label}'")
        computing.add(line.id)

        node = {"type": _node_type(line.style), "label": line.label}

        if line.engine in ("Group", "Accounts"):
            line_balances, line_df = await period_balances(line)
            acct_ids = await _resolve_account_ids(line, line_balances)
            children = []
            total = 0.0
            for aid in acct_ids:
                bal = line_balances[aid]
                amt = _signed(bal, line.sign)
                total += amt
                children.append(
                    {
                        "type": "account",
                        "label": f"{bal['code']} {bal['name']}",
                        "amount": round_money(amt, currency),
                        "drill_down": _drill_down_filter(aid, line_df, company_id),
                    }
                )
            children.sort(key=lambda n: n["label"])
            node["amount"] = round_money(total, currency)
            if node["type"] == "section":
                node["children"] = children
                node["show_total"] = bool(line.show_total)
            value = total

        elif line.engine == "Header":
            child_nodes = []
            total = 0.0
            for child in sorted(children_map.get(line.id, []), key=lambda x: x.sequence):
                amt = await amount_of(child)
                child_nodes.append(nodes[child.id])
                # A header totals its DETAIL lines. A Subtotal/Total child is a
                # presentational aggregate of its siblings (e.g. "Total equity" under an
                # "Equity and liabilities" header), so adding it too would double-count the
                # section. Render it, but don't re-sum it.
                if child.style not in ("Subtotal", "Total"):
                    total += amt
            node["amount"] = round_money(total, currency)
            node["children"] = child_nodes
            node["show_total"] = bool(line.show_total)
            value = total

        elif line.engine == "Formula":
            ns = {}
            for nm in extract_names(line.formula):
                ref = by_code.get(nm)
                if ref is None:
                    raise FormulaError(f"Formula on '{line.label}' references unknown line code '{nm}'")
                ns[nm] = await amount_of(ref)
            value = float(safe_eval(line.formula, ns))
            node["amount"] = round_money(value, currency)

        else:  # tax_tag (Phase 8) / header-less / unknown -> no value
            value = 0.0
            node["amount"] = 0.0

        computing.discard(line.id)
        computed[line.id] = value
        nodes[line.id] = node
        return value

    top = sorted(children_map.get(None, []), key=lambda x: x.sequence)
    for ln in top:
        await amount_of(ln)
    return [nodes[ln.id] for ln in top]


async def build_report(report, *, date_from=None, date_to=None, as_of_date=None, company_id=None, comparison="None"):
    """Compute a FinancialReport into the server-driven report tree dict — for one company:
    `company_id`, else the company being acted for."""
    company_id = company_id or env_ctx.get().company_id
    await check_books(await get_model("Company").filter(id=company_id).first() if company_id else None)
    sections = await _build_tree(report, date_from, date_to, as_of_date, company_id)

    result = {
        "title": report.name,
        "date_mode": report.date_mode,
        "format": report.report_format,
        "sections": sections,
    }
    if report.date_mode == "As of Date":
        result["as_of_date"] = str(as_of_date) if as_of_date else None
    else:
        result["date_from"] = str(date_from) if date_from else None
        result["date_to"] = str(date_to) if date_to else None

    # Company name + currency (mirrors the existing builders' tail).
    if company_id:
        Company = get_model("Company")
        company = await Company.filter(id=company_id).prefetch_related("currency").first()
        if company:
            result["company_name"] = company.name
            if company.currency:
                result["currency_symbol"] = company.currency.symbol or company.currency.name
                result["currency_position"] = company.currency.position or "Before"

    # Comparison: rerun with shifted dates and merge (reuse the existing helpers).
    if comparison and comparison != "None" and report.report_kind in ("Profit & Loss", "Balance Sheet", "Cash Flow"):
        # report_kind and the comparison-helper's report_type now share the same
        # human-readable vocabulary, so pass it through directly (no snake mapping).
        fiscal_start = None
        if report.report_kind == "Balance Sheet":
            fiscal_start, _end = await get_model("Configuration").fiscal_year(as_of_date, company_id)
        comp_dates = _compute_comparison_dates(
            report.report_kind,
            comparison,
            fiscal_start=fiscal_start,
            date_from=date_from,
            date_to=date_to,
            as_of_date=as_of_date,
        )
        if comp_dates:
            comp_sections = await _build_tree(
                report,
                comp_dates.get("date_from", date_from),
                comp_dates.get("date_to", date_to),
                comp_dates.get("as_of_date", as_of_date),
                company_id,
            )
            _merge_comparison(result, {"sections": comp_sections})
            if report.date_mode == "As of Date":
                result["comparison_label"] = readable_date(comp_dates["as_of_date"])
            else:
                result["comparison_label"] = readable_date_range(
                    comp_dates["date_from"], comp_dates["date_to"]
                )

    return result
