# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Consolidation compute engine.

Materialises a ConsolidationRun into ConsolidationLine rows — the full worksheet.
Pipeline, per run:

  1. resolve/refresh translation rates (closing/average/historical) per source
     currency onto editable ConsolidationRate rows;
  2. for each entity, fetch its trial balance (balance-sheet accounts cumulative to
     the closing date, P&L accounts as period movement), translate each account by
     its rate class, scale by ownership for Proportional, and emit Entity lines. The
     P&L booked BEFORE the period is earlier periods' profit — retained earnings — and
     is emitted as such (at the historical rate) rather than dropped;
  3. plug each entity's translated trial balance back to zero with a CTA line
     (the residual from mixed-rate translation, and nothing else) — this is the
     current-rate method;
  4. carve out non-controlling interest for partially-owned Full-method entities: the
     minority's share of equity at the start of the period AND of the period's profit;
  5. bring equity-method entities in as a single share-of-profit pickup instead;
  6. reverse intercompany postings (auto-detected via each member company's
     Inter-Company Contact) and route any unmatched residual to the IC-difference account;
  7. apply top-side ConsolidationAdjustments as balanced group-level pairs.

Every step is emitted as signed, debit-positive ConsolidationLines, so the whole
worksheet sums to ~zero when it ties out — `is_balanced` just checks that total.
"""

from datetime import datetime

from fullfinity.engine.base import get_model, env_ctx, UserError, t
from fullfinity.engine.utils import round_float, rounding_to_digits, utc_now

ASSET_TYPES = {"Bank and Cash", "Receivable", "Current Assets", "Non-Current Assets",
               "Prepayments", "Fixed Assets"}
LIABILITY_TYPES = {"Payable", "Current Liability", "Credit Card", "Non-Current Liability"}
EQUITY_TYPES = {"Equity"}
CYE_TYPES = {"Current Year Earnings"}
PL_TYPES = {"Income", "Other Income", "Expense", "Cost of Revenue", "Depreciation", "Finance Cost"}

# Accounts whose balance is a period movement (P&L); everything else is a cumulative
# balance as of the closing date.
_PERIOD_TYPES = sorted(PL_TYPES)

# Balance tolerance in presentation-currency units (rounding accumulation guard).
_TOL = 1.0


# Marks the line carrying the minority's share of the period's profit.
NCI_PROFIT_NOTE = "Profit attributable to non-controlling interest"


def _digits(currency):
    """Decimal places a currency's amounts are stated to — 3 for a dinar, 0 for a yen.
    Amounts are rounded to them HALF UP (round_float), never with Python's round()."""
    return rounding_to_digits(currency.rounding if currency else None, default=2)


def _half_unit(digits):
    """Half the currency's smallest unit: below it an amount rounds to zero."""
    return 0.5 * 10 ** -digits


def _rate_for(account_type, closing, average, historical):
    """Current-rate method: assets/liabilities at closing, income/expense (and
    accumulated earnings) at average, contributed equity at historical."""
    if account_type in PL_TYPES or account_type in CYE_TYPES:
        return average, "Average"
    if account_type in EQUITY_TYPES:
        return historical, "Historical"
    return closing, "Closing"


async def _fetch_entity_balances(company_id, date_from, date_to, ic_contact_ids=None):
    """Trial balance for a company: {account_id: {code,name,type,debit,credit,earlier}}.

    Balance-sheet accounts are cumulative through date_to; P&L accounts are the
    movement over [date_from, date_to], and `earlier` is what a P&L account held before
    date_from (debit-positive) — earlier periods' profit, which the caller carries as
    retained earnings. When ic_contact_ids is given, only postings tagged to those
    intercompany contacts are summed (the amount to eliminate)."""
    env = env_ctx.get()
    params = [company_id, date_from, date_to, _PERIOD_TYPES]
    ic_clause = ""
    if ic_contact_ids:
        params.append(list(ic_contact_ids))
        ic_clause = f"AND jel.contact_id = ANY(${len(params)})"

    query = f"""
        SELECT a.id AS account_id, a.code AS code, a.name AS name, a.type AS type,
               COALESCE(SUM(
                   CASE WHEN a.type = ANY($4)
                        THEN (CASE WHEN je.date >= $2 THEN jel.debit ELSE 0 END)
                        ELSE jel.debit END), 0) AS debit,
               COALESCE(SUM(
                   CASE WHEN a.type = ANY($4)
                        THEN (CASE WHEN je.date >= $2 THEN jel.credit ELSE 0 END)
                        ELSE jel.credit END), 0) AS credit,
               COALESCE(SUM(
                   CASE WHEN a.type = ANY($4) AND je.date < $2
                        THEN jel.debit - jel.credit ELSE 0 END), 0) AS earlier
        FROM journalentryline jel
        JOIN journalentry je ON je.id = jel.entry_id
        JOIN account a ON a.id = jel.account_id
        WHERE je.state = 'Posted' AND je.company_id = $1 AND je.date <= $3 {ic_clause}
        GROUP BY a.id, a.code, a.name, a.type
    """
    rows = await env.execute_sql(query, *params)
    return {
        r["account_id"]: {
            "code": r["code"], "name": r["name"], "type": r["type"],
            "debit": float(r["debit"]), "credit": float(r["credit"]),
            "earlier": float(r["earlier"]),
        }
        for r in rows
    }


async def _resolve_special_account(group, ref_company_id, override_id, role, label):
    """Resolve a group-level account (CTA/NCI/IC-difference/associate) — explicit
    override on the group first, else the role mapping."""
    Account = get_model("Account")
    if override_id:
        return override_id
    acct = await Account.resolve_role(role, company_id=ref_company_id, required=False)
    if acct is None:
        raise UserError(
            t(
                "No account is mapped for '{label}'. Set it on the consolidation group, or map the "
                "'{role}' role under Accounting → Setup → Key Accounts.",
                label=label, role=role,
            )
        )
    return acct.id


async def compute_run(run):
    ConsolidationEntity = get_model("ConsolidationEntity")
    ConsolidationLine = get_model("ConsolidationLine")
    ConsolidationRate = get_model("ConsolidationRate")
    ConsolidationAccountMap = get_model("ConsolidationAccountMap")
    ConsolidationAdjustment = get_model("ConsolidationAdjustment")
    CurrencyRate = get_model("CurrencyRate")
    Account = get_model("Account")

    await run.fetch_related("group")
    group = run.group
    await group.fetch_related("currency")
    group_currency_id = group.currency_id
    if not group_currency_id:
        raise UserError("The consolidation group has no presentation currency.")
    # Group amounts are stated to the presentation currency's precision, an entity's local
    # amounts to its own company currency's — a dinar subsidiary keeps its fils, a yen
    # group shows whole yen. Two decimals for everything dropped the fils on both sides.
    gd = _digits(group.currency)
    g_half = _half_unit(gd)

    entities = await ConsolidationEntity.filter(group__id=group.id).order_by("sequence ASC").all()
    if not entities:
        raise UserError("Add at least one entity to the group before consolidating.")

    meta = []  # (entity, company_id, company_currency_id)
    local_digits = {group_currency_id: gd}  # currency_id -> decimal places
    contact_ids = set()
    for e in entities:
        await e.fetch_related("company")
        comp = e.company
        await comp.fetch_related("currency")
        meta.append((e, comp.id, comp.currency_id))
        local_digits[comp.currency_id] = _digits(comp.currency)
        if comp.intercompany_contact_id:
            contact_ids.add(comp.intercompany_contact_id)

    # Reference company for rate defaults: the group's holding company, else an entity
    # whose base currency is the presentation currency, else the first entity.
    ref_company_id = group.reference_company_id
    if not ref_company_id:
        ref_company_id = next((cid for (_e, cid, ccy) in meta if ccy == group_currency_id), None)
    if not ref_company_id:
        ref_company_id = meta[0][1]

    # --- 1. Translation rates per source currency (respect Manual overrides) -------
    existing = {r.currency_id: r for r in await ConsolidationRate.filter(run__id=run.id).all()}
    rate_map = {group_currency_id: (1.0, 1.0, 1.0)}
    for ccy_id in {ccy for (_e, _c, ccy) in meta}:
        rec = existing.get(ccy_id)
        if rec and rec.source == "Manual":
            rate_map[ccy_id] = (rec.closing_rate, rec.average_rate, rec.historical_rate)
            continue
        closing = await CurrencyRate.convert(1.0, ccy_id, group_currency_id, ref_company_id, run.date_to)
        historical = await CurrencyRate.convert(1.0, ccy_id, group_currency_id, ref_company_id, run.date_from)
        avg_src = await CurrencyRate.get_average_rate(ccy_id, ref_company_id, run.date_from, run.date_to)
        avg_grp = await CurrencyRate.get_average_rate(group_currency_id, ref_company_id, run.date_from, run.date_to)
        average = (avg_src / avg_grp) if avg_grp else closing
        rate_map[ccy_id] = (closing, average, historical)
        if rec:
            await rec.update(closing_rate=closing, average_rate=average,
                             historical_rate=historical, source="Auto")
        else:
            await ConsolidationRate.create(
                run=run.id, currency=ccy_id, closing_rate=round(closing, 6),
                average_rate=round(average, 6), historical_rate=round(historical, 6), source="Auto",
            )

    # Account remap (subsidiary chart -> group chart), and target account info.
    maps = await ConsolidationAccountMap.filter(group__id=group.id).all()
    remap = {m.source_account_id: m.target_account_id for m in maps}
    info = {}  # account_id -> (code, name, type)
    if remap:
        for a in await Account.filter(id__in=list(set(remap.values()))).all():
            info[a.id] = (a.code, a.name, a.type)

    def acct_info(aid, fallback):
        if aid in info:
            return info[aid]
        return fallback

    # --- wipe prior worksheet -----------------------------------------------------
    await ConsolidationLine.filter(run__id=run.id).delete()
    new_lines = []

    def emit(entity_id, company_id, account_id, code, name, atype, line_type,
             amount_group, amount_local=0.0, currency_local=None, rate=1.0, rate_kind="-", note=None):
        new_lines.append({
            "run": run.id, "entity": entity_id, "company": company_id, "account": account_id,
            "account_code": code, "account_name": name, "account_type": atype,
            "line_type": line_type,
            "amount_local": round_float(amount_local, digits=local_digits.get(currency_local, gd)),
            "rate": round(rate, 6),
            "rate_kind": rate_kind, "amount_group": round_float(amount_group, digits=gd),
            "currency_local": currency_local, "note": note,
        })

    elim_by_account = {}  # account_id -> [amount_group, (code,name,type)]
    nci_total = 0.0
    nci_profit_total = 0.0

    # --- 2-5. Per entity ----------------------------------------------------------
    for (e, company_id, ccy_id) in meta:
        closing, average, historical = rate_map.get(ccy_id, (1.0, 1.0, 1.0))
        ld = local_digits.get(ccy_id, 2)
        balances = await _fetch_entity_balances(company_id, run.date_from, run.date_to)

        if e.method == "Equity":
            # Equity method: don't line-consolidate. Bring in the group's share of the
            # investee's period profit (share-of-profit pickup); the matching debit
            # raises the carrying value of the investment.
            pl_signed = 0.0
            for aid, bal in balances.items():
                atype = acct_info(remap.get(aid, aid), (bal["code"], bal["name"], bal["type"]))[2]
                if atype in PL_TYPES:
                    pl_signed += (bal["debit"] - bal["credit"]) * average
            net_income = -pl_signed  # profit positive
            pickup = net_income * e.ownership_percent / 100.0
            if abs(pickup) < g_half:
                continue
            inv_id = await _resolve_special_account(group, ref_company_id, None,
                                                    "investment_in_associates", "Investment in Associates")
            prof_id = await _resolve_special_account(group, ref_company_id, None,
                                                     "share_of_associate_profit", "Share of Associate Profit")
            inv = acct_info(inv_id, None) or _acct_tuple(await Account.filter(id=inv_id).first())
            prof = acct_info(prof_id, None) or _acct_tuple(await Account.filter(id=prof_id).first())
            emit(e.id, company_id, inv_id, inv[0], inv[1], inv[2], "Equity Pickup",
                 pickup, note="Investment in associate (share of profit)")
            emit(e.id, company_id, prof_id, prof[0], prof[1], prof[2], "Equity Pickup",
                 -pickup, note="Share of associate profit")
            continue

        scale = (e.ownership_percent or 100.0) / 100.0 if e.method == "Proportional" else 1.0

        entity_group_sum = 0.0
        pl_group_sum = 0.0  # the period's P&L, debit-positive (a profit is negative)
        earlier_local = 0.0  # P&L booked before the period, debit-positive
        equity_lines = []  # (account_id, code, name, type, amount_group) for NCI base
        for aid, bal in balances.items():
            # The worksheet line is the GROUP account the source maps to, so it is
            # described — and its rate class chosen — by that target, not the source.
            target_id = remap.get(aid, aid)
            code, name, atype = acct_info(target_id, (bal["code"], bal["name"], bal["type"]))
            earlier_local += bal["earlier"]
            signed_local = (bal["debit"] - bal["credit"]) * scale
            if abs(signed_local) < 1e-9:
                continue
            rate, kind = _rate_for(atype, closing, average, historical)
            amount_local = round_float(signed_local, digits=ld)
            amount_group = round_float(amount_local * rate, digits=gd)
            entity_group_sum += amount_group
            emit(e.id, company_id, target_id, code, name, atype, "Entity",
                 amount_group, amount_local=amount_local, currency_local=ccy_id, rate=rate, rate_kind=kind)
            if atype in EQUITY_TYPES or atype in CYE_TYPES:
                equity_lines.append((target_id, code, name, atype, amount_group))
            elif atype in PL_TYPES:
                pl_group_sum += amount_group

        # --- 2b. Earlier periods' profit, as retained earnings -----------------------
        # P&L accounts restart at the period, so what they held before it is profit
        # already earned — equity. Dropped, it would land in the CTA plug below and
        # report years of earnings as a translation difference.
        earlier_local = round_float(earlier_local * scale, digits=ld)
        if abs(earlier_local) >= _half_unit(ld):
            retained = await Account.resolve_role("retained_earnings", company_id=company_id, required=False)
            if retained is None:
                raise UserError(
                    "No account is mapped for Retained Earnings. Map the Retained Earnings role "
                    "under Accounting → Setup → Key Accounts."
                )
            target_id = remap.get(retained.id, retained.id)
            code, name, atype = acct_info(target_id, _acct_tuple(retained))
            amount_group = round_float(earlier_local * historical, digits=gd)
            entity_group_sum += amount_group
            emit(e.id, company_id, target_id, code, name, atype, "Entity",
                 amount_group, amount_local=earlier_local, currency_local=ccy_id,
                 rate=historical, rate_kind="Historical", note="Earnings of earlier periods")
            equity_lines.append((target_id, code, name, atype, amount_group))

        # --- 3. CTA plug — the residual from mixed-rate translation ---------------
        cta_group = round_float(-entity_group_sum, digits=gd)
        if abs(cta_group) >= g_half:
            cta_id = await _resolve_special_account(group, ref_company_id, group.cta_account_id,
                                                    "cta", "CTA Account")
            cta = acct_info(cta_id, None) or _acct_tuple(await Account.filter(id=cta_id).first())
            emit(e.id, company_id, cta_id, cta[0], cta[1], cta[2], "CTA",
                 cta_group, rate_kind="Historical", note="Cumulative translation adjustment")
            equity_lines.append((cta_id, cta[0], cta[1], cta[2], cta_group))

        # --- 4. Non-controlling interest (Full, partial ownership) ----------------
        # The minority owns its share of everything in equity — including the profit of
        # THIS period, which is still sitting in the P&L accounts rather than in equity.
        minority = 1.0 - (e.ownership_percent or 100.0) / 100.0
        if e.method == "Full" and minority > 1e-9 and (equity_lines or abs(pl_group_sum) >= g_half):
            equity_sum = sum(a for (_i, _c, _n, _t, a) in equity_lines)
            for (aid, code, name, atype, amt) in equity_lines:
                emit(e.id, company_id, aid, code, name, atype, "NCI",
                     -minority * amt, note="Minority share reclassified to NCI")
            # Their share of the period's profit (positive for a profit), taken from the
            # owners' share: the income statement keeps 100% of revenue and expenses and
            # attributes the result between the two.
            nci_profit = round_float(minority * -pl_group_sum, digits=gd)
            if abs(nci_profit) >= g_half:
                share_id = await _resolve_special_account(group, ref_company_id, None,
                                                          "nci_share_of_profit", "NCI Share of Profit")
                share = acct_info(share_id, None) or _acct_tuple(await Account.filter(id=share_id).first())
                emit(e.id, company_id, share_id, share[0], share[1], share[2], "NCI",
                     nci_profit, note=NCI_PROFIT_NOTE)
                nci_profit_total += nci_profit
            nci_id = await _resolve_special_account(group, ref_company_id, group.nci_account_id,
                                                    "non_controlling_interest", "NCI Account")
            nci = acct_info(nci_id, None) or _acct_tuple(await Account.filter(id=nci_id).first())
            nci_line = minority * equity_sum - nci_profit
            emit(e.id, company_id, nci_id, nci[0], nci[1], nci[2], "NCI",
                 nci_line, note="Non-controlling interest")
            nci_total += -nci_line

        # --- 6a. Gather this entity's intercompany postings to reverse ------------
        if contact_ids:
            ic_balances = await _fetch_entity_balances(company_id, run.date_from, run.date_to, contact_ids)
            for aid, bal in ic_balances.items():
                target_id = remap.get(aid, aid)
                code, name, atype = acct_info(target_id, (bal["code"], bal["name"], bal["type"]))
                signed_local = (bal["debit"] - bal["credit"]) * scale
                if abs(signed_local) < 1e-9:
                    continue
                rate, _kind = _rate_for(atype, closing, average, historical)
                slot = elim_by_account.setdefault(target_id, [0.0, (code, name, atype)])
                slot[0] += -round_float(signed_local * rate, digits=gd)

    # --- 6b. Emit intercompany eliminations + residual plug -----------------------
    elim_residual = 0.0
    for aid, (amount_group, (code, name, atype)) in elim_by_account.items():
        if abs(amount_group) < g_half:
            continue
        emit(None, None, aid, code, name, atype, "Elimination", amount_group,
             note="Intercompany elimination")
        elim_residual += amount_group
    elim_residual = round_float(elim_residual, digits=gd)
    if abs(elim_residual) >= g_half:
        diff_id = await _resolve_special_account(group, ref_company_id, None,
                                                 "intercompany_difference", "Intercompany Difference")
        diff = acct_info(diff_id, None) or _acct_tuple(await Account.filter(id=diff_id).first())
        emit(None, None, diff_id, diff[0], diff[1], diff[2], "Elimination",
             -elim_residual, note="Unmatched intercompany residual")

    # --- 7. Top-side consolidation adjustments ------------------------------------
    adjustments = await ConsolidationAdjustment.filter(run__id=run.id).order_by("sequence ASC").all()
    for adj in adjustments:
        for acct_id, sign in ((adj.debit_account_id, 1.0), (adj.credit_account_id, -1.0)):
            a = await Account.filter(id=acct_id).first()
            if not a:
                continue
            emit(None, None, a.id, a.code, a.name, a.type, "Adjustment",
                 sign * adj.amount, note=adj.label)

    if new_lines:
        await ConsolidationLine.create(new_lines)

    # --- Summary ------------------------------------------------------------------
    assets = liabilities = equity = pl = total = 0.0
    cta_sum = 0.0
    for ln in new_lines:
        ag = ln["amount_group"]
        total += ag
        atype = ln["account_type"]
        if ln["line_type"] == "CTA":
            cta_sum += ag
        if atype in ASSET_TYPES:
            assets += ag
        elif atype in LIABILITY_TYPES:
            liabilities += ag
        elif atype in EQUITY_TYPES or atype in CYE_TYPES:
            equity += ag
        elif atype in PL_TYPES:
            pl += ag

    await run.update(
        state="Computed",
        computed_at=utc_now(),
        total_assets=round_float(assets, digits=gd),
        total_liabilities=round_float(-liabilities, digits=gd),
        total_equity=round_float(-equity, digits=gd),
        net_income=round_float(-pl, digits=gd),
        cta_amount=round_float(-cta_sum, digits=gd),
        nci_amount=round_float(nci_total, digits=gd),
        nci_net_income=round_float(nci_profit_total, digits=gd),
        elimination_difference=round_float(elim_residual, digits=gd),
        is_balanced=abs(total) < _TOL,
    )


def _acct_tuple(a):
    if not a:
        return ("", "", "")
    return (a.code, a.name, a.type)


_INCOME_TYPES = {"Income", "Other Income"}
_EXPENSE_TYPES = {"Expense", "Cost of Revenue", "Depreciation", "Finance Cost"}


async def build_consolidated_report(run, report_type):
    """Build a consolidated Balance Sheet or Income Statement from a computed run's
    worksheet lines, in the exact server-driven tree shape the DrillDownReport
    frontend renders — so the group statements reuse the same report UI as the
    per-company ones, with zero frontend work."""
    ConsolidationLine = get_model("ConsolidationLine")
    if run.state == "Draft":
        raise UserError("Compute this consolidation before opening its statements.")

    await run.fetch_related("group")
    group = run.group
    await group.fetch_related("currency")
    ccy = group.currency
    gd = _digits(ccy)  # every figure here is in the presentation currency
    g_half = _half_unit(gd)

    lines = await ConsolidationLine.filter(run__id=run.id).all()
    # Consolidated balance per account (sum every worksheet contribution).
    agg = {}  # (code, name, type) -> amount_group
    for ln in lines:
        key = (ln.account_code, ln.account_name, ln.account_type)
        agg[key] = agg.get(key, 0.0) + ln.amount_group

    def section(label, type_filter, present_sign):
        children = []
        total = 0.0
        for (code, name, atype), amt in agg.items():
            if atype not in type_filter:
                continue
            val = round_float(present_sign * amt, digits=gd)
            if abs(val) < g_half:
                continue
            total += val
            children.append({"type": "account", "label": f"{code} {name}", "amount": val})
        children.sort(key=lambda n: n["label"])
        return {"type": "section", "label": label, "amount": round_float(total, digits=gd),
                "children": children, "show_total": True}

    result = {
        "title": f"{report_type} — {run.name}",
        "format": "Tree",
    }
    if ccy:
        result["currency_symbol"] = ccy.symbol or ccy.name
        result["currency_position"] = ccy.position or "Before"

    if report_type == "Balance Sheet":
        assets = section("Assets", ASSET_TYPES, 1.0)
        liabilities = section("Liabilities", LIABILITY_TYPES, -1.0)
        equity = section("Equity", EQUITY_TYPES | CYE_TYPES, -1.0)
        # P&L not yet closed to reserves — surface the period result within equity so
        # the statement ties out (Assets = Liabilities + Equity).
        net_income = round_float(-sum(a for (c, n, t), a in agg.items() if t in PL_TYPES), digits=gd)
        if abs(net_income) >= g_half:
            equity["children"].append({"type": "account", "label": "Net result for the period",
                                       "amount": net_income})
            equity["amount"] = round_float(equity["amount"] + net_income, digits=gd)
        result["date_mode"] = "As of Date"
        result["as_of_date"] = str(run.date_to)
        result["sections"] = [assets, liabilities, equity]
    else:  # Profit & Loss
        income = section("Income", _INCOME_TYPES, -1.0)
        expenses = section("Expenses", _EXPENSE_TYPES, 1.0)
        result["date_mode"] = "Date Range"
        result["date_from"] = str(run.date_from)
        result["date_to"] = str(run.date_to)
        net_profit = round_float(income["amount"] - expenses["amount"], digits=gd)
        result["sections"] = [
            income, expenses,
            {"type": "summary", "label": "Net Profit", "amount": net_profit},
        ]
        nci_profit = round_float(run.nci_net_income, digits=gd)
        if abs(nci_profit) >= g_half:
            result["sections"] += [
                {"type": "summary", "label": "Attributable to owners of the parent",
                 "amount": round_float(net_profit - nci_profit, digits=gd)},
                {"type": "summary", "label": "Attributable to non-controlling interests",
                 "amount": nci_profit},
            ]
    return result


# The group-level consolidation steps, in the order they read across the worksheet
# (entities first, then these, then the Consolidated total). (line_type, column key, label).
_STEP_COLUMNS = [
    ("Elimination", "elimination", "Eliminations"),
    ("Adjustment", "adjustment", "Adjustments"),
    ("NCI", "nci", "NCI"),
    ("Equity Pickup", "equity_pickup", "Equity Pickup"),
    ("CTA", "cta", "CTA"),
]

# Worksheet row sections, in statement order, each bucketing the account_types it owns.
_WORKSHEET_SECTIONS = [
    ("Assets", ASSET_TYPES),
    ("Liabilities", LIABILITY_TYPES),
    ("Equity", EQUITY_TYPES | CYE_TYPES),
    ("Income", _INCOME_TYPES),
    ("Expenses", _EXPENSE_TYPES),
]


async def build_consolidation_worksheet(run):
    """Build the consolidation working paper: accounts (rows, grouped into statement
    sections) laid out across contribution columns — each subsidiary's translated trial
    balance, then the group-level Eliminations / Adjustments / NCI / CTA steps, then the
    Consolidated total. Amounts are raw debit-positive (the stored ConsolidationLine
    figures the statements are built from), so every row reads left-to-right as
    entity + steps = Consolidated and the whole sheet ties out to zero (debits = credits).

    Returns the same server-driven tree the DrillDownReport frontend renders, extended
    with a `columns` header and per-node `values` map (the multi-column grammar the
    Table/Ledger report formats already use)."""
    ConsolidationLine = get_model("ConsolidationLine")
    Company = get_model("Company")
    if run.state == "Draft":
        raise UserError("Compute this consolidation before opening its worksheet.")

    await run.fetch_related("group")
    group = run.group
    await group.fetch_related("currency")
    ccy = group.currency
    gd = _digits(ccy)  # every column is amount_group, in the presentation currency
    g_half = _half_unit(gd)

    lines = await ConsolidationLine.filter(run__id=run.id).all()

    # Entity columns — one per subsidiary that contributed a trial balance, ordered by name.
    entity_company_ids = []
    for ln in lines:
        if ln.line_type == "Entity" and ln.company_id and ln.company_id not in entity_company_ids:
            entity_company_ids.append(ln.company_id)
    companies = (
        {c.id: c for c in await Company.filter(id__in=entity_company_ids).all()}
        if entity_company_ids else {}
    )
    entity_company_ids.sort(key=lambda cid: companies[cid].name if cid in companies else "")

    def entity_key(cid):
        return f"company_{cid}"

    step_key_by_type = {lt: key for (lt, key, _label) in _STEP_COLUMNS}

    def column_of(ln):
        if ln.line_type == "Entity":
            return entity_key(ln.company_id) if ln.company_id else None
        return step_key_by_type.get(ln.line_type)

    present_types = {ln.line_type for ln in lines}
    columns = [
        {"key": entity_key(cid),
         "label": companies[cid].name if cid in companies else "Entity",
         "numeric": True}
        for cid in entity_company_ids
    ]
    # Only surface a step column the run actually uses (no empty NCI column when there's no NCI).
    for lt, key, label in _STEP_COLUMNS:
        if lt in present_types:
            columns.append({"key": key, "label": label, "numeric": True})
    columns.append({"key": "consolidated", "label": "Consolidated", "numeric": True, "emphasis": True})
    col_keys = [c["key"] for c in columns]

    # Aggregate amount_group per account per column; Consolidated is the row sum.
    accounts = {}  # account_id -> {code, name, type, values: {col_key: amount}}
    for ln in lines:
        rec = accounts.get(ln.account_id)
        if rec is None:
            rec = {"code": ln.account_code or "", "name": ln.account_name or "",
                   "type": ln.account_type or "", "values": {c: 0.0 for c in col_keys}}
            accounts[ln.account_id] = rec
        col = column_of(ln)
        amt = ln.amount_group
        if col:
            rec["values"][col] += amt
        rec["values"]["consolidated"] += amt

    sections = []
    for label, type_filter in _WORKSHEET_SECTIONS:
        children = []
        subtotal = {c: 0.0 for c in col_keys}
        for rec in accounts.values():
            if rec["type"] not in type_filter:
                continue
            if all(abs(v) < g_half for v in rec["values"].values()):
                continue  # drop an all-zero account row
            for c in col_keys:
                subtotal[c] += rec["values"][c]
            children.append({
                "type": "account",
                "label": f"{rec['code']} {rec['name']}".strip(),
                "values": {c: round_float(rec["values"][c], digits=gd) for c in col_keys},
            })
        if not children:
            continue
        children.sort(key=lambda n: n["label"])
        sections.append({
            "type": "section", "label": label, "show_total": True,
            "values": {c: round_float(subtotal[c], digits=gd) for c in col_keys},
            "children": children,
        })

    # Trial-balance tie-out: the Consolidated column across every account nets to zero.
    grand_consolidated = round_float(sum(rec["values"]["consolidated"] for rec in accounts.values()), digits=gd)

    result = {
        "title": t("Consolidation Worksheet — {run}", run=run.name),
        "format": "Tree",
        "columns": columns,
        "sections": sections,
        "date_mode": "As of Date",
        "as_of_date": str(run.date_to),
        "balanced": abs(grand_consolidated) < 0.5,
        "balance_label": {
            "ok": "Worksheet ties out (debits = credits)",
            "bad": "Worksheet does not tie out",
        },
    }
    if ccy:
        result["currency_symbol"] = ccy.symbol or ccy.name
        result["currency_position"] = ccy.position or "Before"
    return result
