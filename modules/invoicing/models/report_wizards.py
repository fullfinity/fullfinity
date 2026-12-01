# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Count, Sum
from fullfinity.engine.utils import is_zero, money_is_zero, round_float, round_money
import math
from datetime import timedelta
from collections import defaultdict
from typing import NamedTuple

from ._ledger import (
    BS_TYPES,
    PL_TYPES,
    account_row,
    accounts_by_id,
    account_balances,
    check_books,
    posted_items,
    retained_earnings_label,
    total_balance,
)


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


async def _aged_report(wizard, account_type: str, sign: int):
    """Aged receivables / payables: each contact's open balance, by how overdue it is.

    The total equals the receivable (payable) accounts' balance in the ledger — every
    item counts, including those of a contact owed money back (a credit balance, shown
    negative) and those posted with no contact. Leaving either out made the report
    disagree with the ledger it summarises.

    An item ages from its due date (else its entry date). Within a contact, what was paid
    or credited is set against the OLDEST amounts first; a credit beyond everything owed
    stays as a negative current amount.

    `sign` is +1 for receivables (debit is owed to us) and -1 for payables.
    """
    await wizard.fetch_related("company", "contact", "company__currency")
    await check_books(wizard.company)
    company_id = wizard.company.id
    # "Nothing owed" is judged at the company currency's own precision: a fixed half-cent
    # dropped a dinar contact owing 4 fils, and the total no longer matched the ledger.
    currency = wizard.company.currency
    as_of = wizard.as_of_date or await company_today(company_id)
    buckets = _get_aging_buckets(wizard.aging_periods)
    bucket_names = [b[0] for b in buckets]

    where = posted_items(company_id, as_of) & Q(account__type=account_type)
    if wizard.contact:
        where &= Q(contact__id=wizard.contact.id)

    with as_company(company_id):
        groups = await account_balances(where, "contact__id", "due_date", "entry__date")

    def bucket_of(day):
        overdue = (as_of - day).days
        for name, low, high in buckets:
            if low <= overdue <= high:
                return name
        return bucket_names[-1]

    contact_data = {}
    for (contact_id, due_date, entry_date), (debit, credit) in groups.items():
        data = contact_data.setdefault(contact_id, {"buckets": {name: 0.0 for name in bucket_names}, "total": 0.0})
        amount = sign * (debit - credit)
        data["buckets"][bucket_of(due_date or entry_date)] += amount
        data["total"] += amount

    for data in contact_data.values():
        surplus = 0.0
        for name in bucket_names:
            if data["buckets"][name] < 0:
                surplus += data["buckets"][name]
                data["buckets"][name] = 0.0
        for name in reversed(bucket_names):
            if surplus >= 0:
                break
            reduction = min(data["buckets"][name], -surplus)
            data["buckets"][name] -= reduction
            surplus += reduction
        data["buckets"][bucket_names[0]] += surplus  # a credit beyond everything owed

    contact_data = {cid: d for cid, d in contact_data.items() if not money_is_zero(d["total"], currency)}
    with elevate():
        names = {
            c.id: c.name
            for c in await get_model("Contact").filter(id__in=[cid for cid in contact_data if cid]).include_archived().all()
        }
    for contact_id, data in contact_data.items():
        data["contact_name"] = names.get(contact_id) or t("No Contact")

    contacts = sorted(contact_data.values(), key=lambda d: (d["contact_name"] or "").lower())
    bucket_totals = {name: sum(d["buckets"][name] for d in contacts) for name in bucket_names}
    return {
        "as_of_date": as_of.isoformat(),
        "aging_periods": wizard.aging_periods,
        "bucket_names": bucket_names,
        "contacts": contacts,
        "bucket_totals": bucket_totals,
        "grand_total": sum(d["total"] for d in contacts),
        "company_name": wizard.company.name,
    }


# Long-term assets: what the cash flow statement reports under investing activities.
_INVESTING_TYPES = ("Fixed Assets", "Non-Current Assets")
# What a disposal's gain or loss can be booked to — any result account but depreciation,
# which is its own non-cash adjustment.
_DISPOSAL_RESULT_TYPES = tuple(type_ for type_ in PL_TYPES if type_ != "Depreciation")


async def _entry_ids(where):
    """The ids of the journal entries with at least one item matching `where`."""
    rows = await (
        get_model("JournalEntryLine")
        .filter(where)
        .order_by()
        .annotate(n=Count("id"))
        .group_by("entry__id")
        .all()
    )
    return {row["entry__id"] for row in rows}


# Everything but the long-term assets: a disposal debits one of these, a transfer between
# long-term asset accounts does not.
_NON_INVESTING_TYPES = tuple(type_ for type_ in BS_TYPES + PL_TYPES if type_ not in _INVESTING_TYPES)
# A disposal's other balance-sheet side: what the buyer owes for the asset (anything but
# cash and the long-term asset accounts themselves).
_DISPOSAL_RECEIVABLE_TYPES = tuple(
    type_ for type_ in BS_TYPES if type_ not in _INVESTING_TYPES and type_ != "Bank and Cash"
)


# Where money owed for an asset waits until it reaches the bank: the buyer's receivable, an
# asset-sale receivable, or the in-transit Outstanding Receipts account a payment lands on
# first. A disposal debiting anything else on the balance sheet (a supplier's payable it is
# set against, a prepayment) settled the sale without cash — a non-cash investing transaction
# (IAS 7.43), never proceeds.
_CONSIDERATION_TYPES = ("Receivable", "Current Assets")
# How far money owed for an asset is followed on its way to the bank: receivable → payment
# (Outstanding Receipts) → bank clearing is two; the rest is headroom for a further transfer.
_MAX_SETTLEMENT_HOPS = 4
# The rest of a disposal's possible debits off the balance sheet: a debt owed to the buyer
# it is set against, or a prepayment it settles. No cash ever arrives for these.
_OFFSET_TYPES = tuple(type_ for type_ in _DISPOSAL_RECEIVABLE_TYPES if type_ not in _CONSIDERATION_TYPES)


class DisposalCashFlows(NamedTuple):
    """What the period's asset disposals mean for the cash flow statement.

    - `result`: the gain (positive) or loss booked, backed out of operating activities.
    - `proceeds`: cash received for disposals in the period — the investing inflow.
    - `still_owed`: of what the period's disposals were sold for, what had not reached the
      bank by the period's end — a non-cash investing transaction (IAS 7.43).
    - `offset`: what the period's disposals were set against instead of being paid — a debt
      owed to the buyer, a prepayment — also non-cash (IAS 7.43).
    """

    result: float
    proceeds: float
    still_owed: float
    offset: float


def _entry_date(line):
    return line.entry.date


async def _lines_of_entries(entry_ids):
    """{entry id: [its lines, with their account and entry]}."""
    by_entry = defaultdict(list)
    if entry_ids:
        for line in await get_model("JournalEntryLine").filter(
            Q(entry__id__in=list(entry_ids))
        ).prefetch_related("account", "entry").all():
            by_entry[line.entry_id].append(line)
    return by_entry


async def _disposal_cash_flows(company_id, date_from, date_to, movements, depreciation_entries):
    """The period's asset disposals for the cash flow statement (`DisposalCashFlows`), taking
    their non-cash parts out of `movements` (in place).

    A disposal is recognised by what it does, not by which account it names — so it works on
    any chart and with or without the fixed-asset app: an entry that takes a long-term asset
    off the books (credits one) and debits something OTHER than a long-term asset — what the
    buyer pays or owes, or a loss. A gain or loss line is optional: a sale at exactly book
    value has none and is a disposal all the same. An entry whose debits all land on
    long-term assets too is a transfer between them (capitalising construction in progress,
    a reclassification), not a disposal: nothing left the business. (Buying an asset only
    debits one; depreciation entries are handled by the caller.)

    - `result` is the gain (positive) or loss booked on disposals: not cash, so the caller
      backs it out of operating activities.
    - The asset accounts it releases leave the investing movements: what was released is not
      what was received.
    - What the buyer owes is a non-cash investing transaction until paid (IAS 7.43), so the
      disposal's balance-sheet side leaves the working-capital movements.
    - `proceeds` is the CASH received for disposals in the period (IAS 7.16(b)), however it
      arrived, and only what reached the bank in the period:
        (a) cash the disposal entry debits itself (sold for cash, or a bank line booked
            straight against the asset account — that entry IS the disposal);
        (b) a receipt matched against what the buyer owes;
        (c) a receipt booked against the account holding what the buyer owes but never
            matched (`_trace_consideration`), and a receipt booked straight to an account
            only disposals use for their gain or loss (`_result_account_receipts`);
        (d) each part of a sale paid in instalments, in the period that part arrives.
      Every receipt's movement on the account it settles leaves working capital, so the
      same money is never also an operating collection.

    Net cash still ties to the bank: every amount moved here leaves one activity and enters
    another, or is a non-cash movement that never touched a cash account.
    """
    Line = get_model("JournalEntryLine")
    up_to = posted_items(company_id, date_to)
    period = posted_items(company_id, date_to, date_from)

    all_depreciation = await _entry_ids(up_to & Q(account__type="Depreciation"))
    disposals = (
        await _entry_ids(up_to & Q(account__type__in=list(_INVESTING_TYPES)) & Q(credit__gt=0))
        & await _entry_ids(up_to & Q(account__type__in=list(_NON_INVESTING_TYPES)) & Q(debit__gt=0))
    ) - all_depreciation - set(depreciation_entries)
    if not disposals:
        return DisposalCashFlows(0.0, 0.0, 0.0, 0.0)

    def take_out(account_id, debit, credit):
        moved_debit, moved_credit = movements.get(account_id, (0.0, 0.0))
        movements[account_id] = (moved_debit - debit, moved_credit - credit)

    proceeds = 0.0
    result = 0.0
    offset = 0.0
    in_period = period & Q(entry__id__in=list(disposals))
    if await Line.filter(in_period).exists():
        result_debit, result_credit = await total_balance(
            in_period & Q(account__type__in=list(_DISPOSAL_RESULT_TYPES))
        )
        result = result_credit - result_debit
        for types in (_INVESTING_TYPES, _DISPOSAL_RECEIVABLE_TYPES):
            for account_id, (debit, credit) in (
                await account_balances(in_period & Q(account__type__in=list(types)))
            ).items():
                take_out(account_id, debit, credit)
        cash_debit, cash_credit = await total_balance(in_period & Q(account__type="Bank and Cash"))
        proceeds += cash_debit - cash_credit
        # Disposed of against a debt to the buyer or a prepayment: no cash will ever come.
        offset, _credit = await total_balance(
            in_period & Q(account__type__in=list(_OFFSET_TYPES)) & Q(debit__gt=0)
        )

    received = await _result_account_receipts(up_to, date_from, disposals)
    # The receipt's credit is booked as the disposal's gain: in profit, so backed out with it.
    proceeds += received
    result += received
    with elevate():  # the amounts traced are in this company's currency
        company = await get_model("Company").filter(id=company_id).prefetch_related("currency").first()
    traced, still_owed = await _trace_consideration(
        up_to, date_from, disposals, take_out, company.currency if company else None
    )
    proceeds += traced
    return DisposalCashFlows(result, proceeds, still_owed, offset)


async def _result_account_receipts(up_to, date_from, disposals):
    """The cash of the period's receipts booked straight to a disposal's gain-or-loss account
    — a buyer's payment entered from the bank as "Gain on Disposal" against an asset written
    off without proceeds. That credit is the disposal's gain as much as its cash.

    Only an account DEDICATED to disposals counts: every entry posting to it is a disposal or
    a receipt (its other lines all cash). Cash credited to a result account that also books
    anything else — an invoice, an accrual — cannot be told apart from that other income, so
    it stays operating; giving disposals their own result account (the fixed-asset app ships
    one) is what makes such a receipt readable.
    """
    Line = get_model("JournalEntryLine")
    result_accounts = {
        line.account_id
        for line in await Line.filter(
            up_to & Q(entry__id__in=list(disposals)) & Q(account__type__in=list(_DISPOSAL_RESULT_TYPES))
        ).all()
    }
    if not result_accounts:
        return 0.0
    others = await Line.filter(
        up_to & Q(account__id__in=list(result_accounts)) & Q(entry__id__nin=list(disposals))
    ).prefetch_related("entry").all()
    if not others:
        return 0.0
    dedicated = set(result_accounts)
    for lines in (await _lines_of_entries({line.entry_id for line in others})).values():
        if any(line.account.type != "Bank and Cash" for line in lines if line.account_id not in result_accounts):
            dedicated -= {line.account_id for line in lines}
    return sum(
        line.credit - line.debit
        for line in others
        if line.account_id in dedicated and _entry_date(line) >= date_from
    )


def _owing(amount, currency):
    """Whether `amount` is still money owed — positive, and not nothing in `currency`."""
    return amount > 0 and not money_is_zero(amount, currency)


async def _trace_consideration(up_to, date_from, disposals, take_out, currency):
    """The cash received in the period for what buyers owed for disposed assets, followed
    from each disposal's receivable to the bank; the movements it passes through on the way
    leave working capital (via `take_out`).

    What the buyer owes is settled by a later entry crediting it — found by its match when
    one was made, else by the account it was booked to. Classification follows the NATURE of
    the receipt (IAS 7.16(b): cash from the sale of property, plant and equipment is
    investing), not whether a bookkeeper has matched it yet: money credited to the account
    that holds a buyer's debt for an asset is that debt being paid. Left in operating, an
    unmatched receipt would report the sale as an operating collection and lose it from
    investing for good — and nothing would ever say so. So a receipt nobody matched settles
    the open consideration on its account, oldest disposal first, never more than is still
    owed (anything beyond is not for the asset and stays where it falls), never a disposal
    dated after it, and never one owed by a different contact. A match always wins: matched
    amounts are settled first, and a receipt only lends what no match has claimed. A sale
    booked to the shared trade receivable with no buyer named is settled only by a match:
    every customer's on-account payment lands on that account, and nothing says which of
    them paid for the asset (the fixed-asset app refuses such a sale for this reason).

    An unpaid receivable is no cash at all: it appears nowhere on the statement until money
    arrives — not as proceeds, and not as an operating increase in receivables.

    A receipt that lands in an in-transit account (a payment posted to Outstanding Receipts)
    has not reached the bank: the claim moves to that account and is followed again to the
    bank clearing. A receipt's cash is split by the share of it that settled the asset — bank
    charges taken off it stay operating, and a deposit also paying an invoice carries only
    the asset's share.

    Returns (proceeds, still_owed): `still_owed` is what the disposals dated in the period
    were sold for but had not reached the bank by its end — still due, or on its way through
    an in-transit account — for the non-cash disclosure (IAS 7.43). A part settled without
    cash (a credit note matched against it) is no longer owed.
    """
    Line = get_model("JournalEntryLine")
    Reconciliation = get_model("Reconciliation")
    proceeds = 0.0
    # line id → the claim it carries: {id, account, type, contact, date, total (the line's
    # debit), amount (the part of it owed for an asset), settled, roots ({the disposal line
    # it came from: the part of `amount` owed for that sale})}
    frontier = {
        line.id: {
            "id": line.id, "account": line.account_id, "type": line.account.type,
            "contact": line.contact_id, "date": _entry_date(line), "total": line.debit,
            "amount": line.debit, "settled": 0.0, "roots": {line.id: line.debit},
        }
        for line in await Line.filter(
            up_to & Q(entry__id__in=list(disposals))
            & Q(account__type__in=list(_CONSIDERATION_TYPES)) & Q(debit__gt=0)
        ).prefetch_related("entry", "account").all()
    }
    # Of each sale dated in the period, what has not yet reached the bank.
    owed = {claim["id"]: claim["amount"] for claim in frontier.values() if claim["date"] >= date_from}
    attributed = defaultdict(float)  # receipt line id → its credit already given to a claim

    for _hop in range(_MAX_SETTLEMENT_HOPS):
        if not frontier:
            break
        settlements = []  # (settling line, the part of it that settled an asset's claim)

        # (b) Receipts matched against a claim.
        matches = await Reconciliation.filter(Q(debit_line__in=list(frontier))).all()
        if matches:
            settling = {
                line.id: line
                for line in await Line.filter(
                    up_to & Q(id__in=list({m.credit_line_id for m in matches}))
                ).prefetch_related("entry").all()
            }
            for match in matches:
                line = settling.get(match.credit_line_id)
                if line is None:  # posted after the statement's date
                    continue
                claim = frontier[match.debit_line_id]
                part = match.amount * claim["amount"] / claim["total"]
                claim["settled"] += part
                settlements.append((line, part, claim))

        # (c) Receipts nobody matched, booked to an account holding an open claim.
        open_claims = sorted(
            (
                c for c in frontier.values()
                if _owing(c["amount"] - c["settled"], currency) and (c["contact"] or c["type"] != "Receivable")
            ),
            key=lambda c: (c["date"], c["id"]),
        )
        if open_claims:
            candidates = await Line.filter(
                up_to
                & Q(account__id__in=list({c["account"] for c in open_claims}))
                & Q(credit__gt=0)
                & Q(entry__date__gte=min(c["date"] for c in open_claims))
                & Q(entry__id__nin=list(disposals))
            ).prefetch_related("entry").all()
            if candidates:
                matched = defaultdict(float)
                for match in await Reconciliation.filter(Q(credit_line__in=[c.id for c in candidates])).all():
                    matched[match.credit_line_id] += match.amount
                entry_lines = await _lines_of_entries({c.entry_id for c in candidates})
                for receipt in sorted(candidates, key=lambda line: (_entry_date(line), line.id)):
                    # A receipt sends money where a buyer's payment goes — the bank, or an
                    # in-transit account on its way there. A credit note or a write-off
                    # reduces the debt without paying it, and is no receipt.
                    if not any(
                        other.debit > 0 and other.account_id != receipt.account_id
                        and other.account.type in ("Bank and Cash",) + _CONSIDERATION_TYPES
                        for other in entry_lines[receipt.entry_id]
                    ):
                        continue
                    available = receipt.credit - matched[receipt.id] - attributed[receipt.id]
                    for claim in open_claims:
                        if not _owing(available, currency):
                            break
                        open_amount = claim["amount"] - claim["settled"]
                        if (
                            not _owing(open_amount, currency)
                            or claim["account"] != receipt.account_id
                            or claim["date"] > _entry_date(receipt)
                            or (claim["contact"] and receipt.contact_id and claim["contact"] != receipt.contact_id)
                        ):
                            continue
                        part = min(available, open_amount)
                        claim["settled"] += part
                        attributed[receipt.id] += part
                        available -= part
                        settlements.append((receipt, part, claim))

        # Where each settlement's money went: the bank (proceeds, when in the period), or an
        # in-transit account the claim moves on to.
        entry_lines = await _lines_of_entries({line.entry_id for line, _part, _claim in settlements})
        next_frontier = {}
        for line, part, settled in settlements:
            lines = entry_lines[line.entry_id]
            total_credit = sum(other.credit for other in lines)
            if total_credit <= 0:
                continue
            share = part / total_credit
            cash = sum(other.debit for other in lines if other.account.type == "Bank and Cash") * share
            onward = [
                (other, other.debit * share)
                for other in lines
                if other.debit > 0 and other.account_id != line.account_id
                and other.account.type in _CONSIDERATION_TYPES
            ]
            if _entry_date(line) >= date_from:
                # Only what went to the bank or onward leaves working capital: a bank charge
                # taken off the receipt is an operating expense, and the matching part of the
                # receivable's credit stays beside it.
                take_out(line.account_id, 0.0, cash + sum(amount for _other, amount in onward))
                for other, amount in onward:
                    take_out(other.account_id, amount, 0.0)
                proceeds += cash
            # The sales this claim carries a share of: what went onward is still on its way;
            # the rest (cash, or a settlement without cash) is no longer owed.
            fractions = {root: amount / settled["amount"] for root, amount in settled["roots"].items()}
            resolved = part - sum(amount for _other, amount in onward)
            for root, fraction in fractions.items():
                if root in owed:
                    owed[root] -= resolved * fraction
            for other, amount in onward:
                claim = next_frontier.setdefault(other.id, {
                    "id": other.id, "account": other.account_id, "type": other.account.type,
                    "contact": other.contact_id, "date": _entry_date(other), "total": other.debit,
                    "amount": 0.0, "settled": 0.0, "roots": defaultdict(float),
                })
                claim["amount"] += amount
                for root, fraction in fractions.items():
                    claim["roots"][root] += amount * fraction
        frontier = next_frontier
    return proceeds, sum(amount for amount in owed.values() if _owing(amount, currency))


async def _fiscal_year_start_today():
    """First day of the current fiscal year, for the company acted for — a report's natural
    "year to date" start. Never a 1 January of its own: a company whose year ends on 31
    March opened every report on the wrong year (`Configuration.fiscal_year`)."""
    start, _end = await get_model("Configuration").fiscal_year(await company_today())
    return start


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
        default=lambda self: company_today(),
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
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )
    company = ManyToOne(
        "Company",
        related_name="aged_receivables_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    @Model.client_callable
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
        """Aged receivables, from the posted journal items (see `_aged_report`)."""
        return await _aged_report(self, "Receivable", sign=1)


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
        default=lambda self: company_today(),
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
        filter="Q(is_vendor=True) & Q(entity_type__neq='Address')",
    )
    company = ManyToOne(
        "Company",
        related_name="aged_payables_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    @Model.client_callable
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
        """Aged payables, from the posted journal items (see `_aged_report`)."""
        return await _aged_report(self, "Payable", sign=-1)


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
        default=lambda self: _fiscal_year_start_today(),
    )
    date_to = Date(
        description="To Date",
        required=True,
        default=lambda self: company_today(),
    )
    company = ManyToOne(
        "Company",
        related_name="profit_loss_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )
    comparison = Selection(
        choices=["None", "Previous Period", "Previous Year"],
        default="None",
        description="Comparison",
        hint="Adds columns for an earlier period and the change from it: the same number of days just before this period (Previous Period), or the same dates a year earlier (Previous Year).",
    )

    @Model.client_callable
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
            data["comparison_label"] = readable_date_range(prev_from, prev_to)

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
        """Profit & loss for the period, from the company's posted journal items. Amounts
        are in the company's currency; each account shows its own code and name."""
        await self.fetch_related("company")
        await check_books(self.company)
        company_id = self.company.id

        with as_company(company_id):
            totals = await account_balances(
                posted_items(company_id, self.date_to, self.date_from) & Q(account__type__in=list(PL_TYPES))
            )
            accounts = await accounts_by_id(totals)
        rows = [
            {**account_row(accounts[aid]), "account_type": accounts[aid].type, "total_debit": dr, "total_credit": cr}
            for aid, (dr, cr) in totals.items()
        ]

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

            category_accounts[cat][len(category_accounts[cat])] = {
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
            "company_name": self.company.name,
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
        default=lambda self: company_today(),
    )
    company = ManyToOne(
        "Company",
        related_name="trial_balance_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    @Model.client_callable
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
        """Every account's balance on the as-of date, on its debit or credit side.

        A profit-and-loss account shows only THIS fiscal year: its balance before the year
        began is earlier years' profit, shown once as Retained Earnings — as the balance
        sheet shows it. Listing a revenue account with every year it ever earned made the
        year's figures unreadable, and left no line where those earlier years had gone.
        Amounts are in the company's currency.
        """
        await self.fetch_related("company", "company__currency")
        await check_books(self.company)
        company_id = self.company.id
        as_of = self.as_of_date
        # A zero balance is zero at the company currency's own precision — a fixed half-cent
        # dropped a dinar account holding 4 fils, and the trial balance stopped balancing.
        currency = self.company.currency

        with as_company(company_id):
            fiscal_start, _end = await get_model("Configuration").fiscal_year(as_of, company_id)
            totals = await account_balances(posted_items(company_id, as_of) & Q(account__type__in=list(BS_TYPES)))
            totals.update(
                await account_balances(posted_items(company_id, as_of, fiscal_start) & Q(account__type__in=list(PL_TYPES)))
            )
            earlier_debit, earlier_credit = await total_balance(
                posted_items(company_id, fiscal_start - timedelta(days=1)) & Q(account__type__in=list(PL_TYPES))
            )
            accounts = await accounts_by_id(totals)

        def side(row, net):
            row["debit"] = net if net > 0 else 0.0
            row["credit"] = -net if net < 0 else 0.0
            return row

        balances = []
        for account_id, (debit, credit) in totals.items():
            net = debit - credit
            if money_is_zero(net, currency):
                continue
            account = accounts[account_id]
            balances.append(side({**account_row(account), "account_type": account.type}, net))
        balances.sort(key=lambda row: row["account_code"] or "")

        earlier = earlier_debit - earlier_credit
        if not money_is_zero(earlier, currency):
            balances.append(
                side({"account_code": "", "account_name": retained_earnings_label(), "account_type": "Equity"}, earlier)
            )

        total_debit = sum(row["debit"] for row in balances)
        total_credit = sum(row["credit"] for row in balances)
        return {
            "as_of_date": as_of.isoformat(),
            "fiscal_year_start": fiscal_start.isoformat(),
            "accounts": balances,
            "total_debit": total_debit,
            "total_credit": total_credit,
            "is_balanced": money_is_zero(total_debit - total_credit, currency),
            "company_name": self.company.name,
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
        default=lambda self: _fiscal_year_start_today(),
    )
    date_to = Date(
        description="To Date",
        required=True,
        default=lambda self: company_today(),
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
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    @Model.client_callable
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
        """Each account's items for the period, between its opening and closing balance.

        A balance-sheet account opens with everything posted before the period. A
        profit-and-loss account opens with only what this fiscal year posted before the
        period — at the start of a fiscal year it opens at zero — and earlier years' profit
        opens once, as Retained Earnings, so the openings still add up to zero. A period
        reaching back across a fiscal year end runs its balances on from where the period
        started. Amounts are in the company's currency.
        """
        await self.fetch_related("company", "account", "company__currency")
        await check_books(self.company)
        company_id = self.company.id
        # An account with nothing to show is judged at the company currency's own precision,
        # not a fixed half-cent (which hid a dinar account opening at 4 fils).
        currency = self.company.currency

        if self.account:
            await self.account.fetch_related("companies")
            if self.account.companies and not any(c.id == company_id for c in self.account.companies):
                raise UserError(
                    t(
                        "Account '{code} - {name}' "
                        "is not available for the selected company.",
                        code=self.account.code,
                        name=self.account.name,
                    )
                )
        only = Q(account__id=self.account.id) if self.account else Q()
        day_before = self.date_from - timedelta(days=1)

        with as_company(company_id):
            fiscal_start, _end = await get_model("Configuration").fiscal_year(self.date_from, company_id)
            opening = await account_balances(posted_items(company_id, day_before) & Q(account__type__in=list(BS_TYPES)) & only)
            opening.update(
                await account_balances(
                    posted_items(company_id, day_before, fiscal_start) & Q(account__type__in=list(PL_TYPES)) & only
                )
            )
            earlier = (0.0, 0.0)
            if not self.account:
                earlier = await total_balance(
                    posted_items(company_id, fiscal_start - timedelta(days=1)) & Q(account__type__in=list(PL_TYPES))
                )
            lines = (
                await get_model("JournalEntryLine")
                .filter(posted_items(company_id, self.date_to, self.date_from) & only)
                .prefetch_related("entry", "contact")
                .all()
            )
            lines_by_account = defaultdict(list)
            for line in sorted(lines, key=lambda line: (line.entry.date, line.id)):
                lines_by_account[line.account_id].append(line)
            accounts = await accounts_by_id(set(opening) | set(lines_by_account))

        account_data = []
        for account_id, account in accounts.items():
            debit, credit = opening.get(account_id, (0.0, 0.0))
            opening_balance = debit - credit
            entries = []
            running = opening_balance
            period_debit = period_credit = 0.0
            for line in lines_by_account.get(account_id, []):
                running += line.debit - line.credit
                period_debit += line.debit
                period_credit += line.credit
                entries.append(
                    {
                        "date": line.entry.date.isoformat() if line.entry.date else "",
                        "label": line.label or "",
                        "contact": line.contact.name if line.contact else "",
                        "debit": line.debit,
                        "credit": line.credit,
                        "balance": running,
                    }
                )
            if not entries and money_is_zero(opening_balance, currency):
                continue
            account_data.append(
                {
                    **account_row(account),
                    "opening_balance": opening_balance,
                    "entries": entries,
                    "period_debit": period_debit,
                    "period_credit": period_credit,
                    "closing_balance": opening_balance + period_debit - period_credit,
                }
            )
        account_data.sort(key=lambda row: row["account_code"] or "")

        retained = earlier[0] - earlier[1]
        if not money_is_zero(retained, currency):
            account_data.append(
                {
                    "account_code": "",
                    "account_name": retained_earnings_label(),
                    "opening_balance": retained,
                    "entries": [],
                    "period_debit": 0.0,
                    "period_credit": 0.0,
                    "closing_balance": retained,
                }
            )

        return {
            "date_from": self.date_from.isoformat(),
            "date_to": self.date_to.isoformat(),
            "accounts": account_data,
            "company_name": self.company.name,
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
        default=lambda self: company_today(),
    )
    company = ManyToOne(
        "Company",
        related_name="balance_sheet_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )
    comparison = Selection(
        choices=["None", "Previous Period", "Previous Year"],
        default="None",
        description="Comparison",
        hint="Adds columns for an earlier date and the change from it: the last day of the previous fiscal year (Previous Period), or the same date a year earlier (Previous Year).",
    )

    @Model.client_callable
    async def action_generate_report(self):
        """Generate the Balance Sheet PDF report."""
        data = await self._get_report_data()

        # Comparison mode
        if self.comparison and self.comparison != "None":
            if self.comparison == "Previous Period":
                # The close of the previous fiscal year: the day before this one began.
                fiscal_start, _end = await get_model("Configuration").fiscal_year(
                    self.as_of_date, self.company_id
                )
                prev_as_of = fiscal_start - timedelta(days=1)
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
                "current_year_earnings",
            ]:
                data[f"prev_{k}"] = prev_data.get(k, 0)

            data["has_comparison"] = True
            data["comparison_label"] = readable_date(prev_as_of)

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
        await self.fetch_related("company", "company__currency")
        await check_books(self.company)
        company_id = self.company.id
        pl_types = PL_TYPES

        # Profit before the current fiscal year began is RETAINED earnings; profit since is
        # the current year's: every account's balance, plus the P&L part posted before the
        # fiscal year started.
        with as_company(company_id):
            fiscal_start, _fiscal_end = await get_model("Configuration").fiscal_year(self.as_of_date, company_id)
            totals = await account_balances(posted_items(company_id, self.as_of_date))
            before_year = await account_balances(
                posted_items(company_id, fiscal_start - timedelta(days=1)) & Q(account__type__in=list(PL_TYPES))
            )
            accounts = await accounts_by_id(totals)
        rows = []
        for account_id, (debit, credit) in totals.items():
            before_debit, before_credit = before_year.get(account_id, (0.0, 0.0))
            rows.append(
                {
                    **account_row(accounts[account_id]),
                    "account_id": account_id,
                    "account_type": accounts[account_id].type,
                    "total_debit": debit,
                    "total_credit": credit,
                    "debit_before_year": before_debit,
                    "credit_before_year": before_credit,
                }
            )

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

        # P&L accounts are not shown on a balance sheet; their net is equity, split at the
        # start of the fiscal year into earlier years' (retained) and this year's earnings.
        # Profit is credit - debit for every P&L type alike.
        retained_earnings = 0
        current_year_earnings = 0

        for row in rows:
            account_type = row["account_type"]
            total_debit = float(row["total_debit"])
            total_credit = float(row["total_credit"])

            if account_type in pl_types:
                before = float(row["credit_before_year"]) - float(row["debit_before_year"])
                retained_earnings += before
                current_year_earnings += (total_credit - total_debit) - before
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

        total_equity = sum_category("equity") + retained_earnings + current_year_earnings
        total_liabilities_equity = total_liabilities + total_equity

        return {
            "as_of_date": self.as_of_date.isoformat(),
            "company_name": self.company.name,
            # Account details by category
            "current_asset_accounts": sorted_accounts("current_assets"),
            "non_current_asset_accounts": sorted_accounts("non_current_assets"),
            "current_liability_accounts": sorted_accounts("current_liabilities"),
            "non_current_liability_accounts": sorted_accounts("non_current_liabilities"),
            "equity_accounts": sorted_accounts("equity"),
            "retained_earnings": retained_earnings,
            "current_year_earnings": current_year_earnings,
            "fiscal_year_start": fiscal_start.isoformat(),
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
            "is_balanced": money_is_zero(total_assets - total_liabilities_equity, self.company.currency),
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
        default=lambda self: _fiscal_year_start_today(),
    )
    date_to = Date(
        description="To Date",
        required=True,
        default=lambda self: company_today(),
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
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    @Model.client_callable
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
        await check_books(self.company)
        company_id = self.company.id

        if not self.contact:
            return {
                "date_from": self.date_from.isoformat(),
                "date_to": self.date_to.isoformat(),
                "company_name": self.company.name,
                "contact_name": "",
                "accounts": [],
            }

        mine = Q(contact__id=self.contact.id) & Q(account__type__in=["Receivable", "Payable"])
        with as_company(company_id):
            opening = await account_balances(posted_items(company_id, self.date_from - timedelta(days=1)) & mine)
            lines = (
                await get_model("JournalEntryLine")
                .filter(posted_items(company_id, self.date_to, self.date_from) & mine)
                .prefetch_related("entry")
                .all()
            )
            lines_by_account = defaultdict(list)
            for line in sorted(lines, key=lambda line: (line.entry.date, line.id)):
                lines_by_account[line.account_id].append(line)
            accounts = await accounts_by_id(set(opening) | set(lines_by_account))

        account_list = []
        for account_id, account in accounts.items():
            debit, credit = opening.get(account_id, (0.0, 0.0))
            balance = debit - credit
            entries = []
            running = balance
            for line in lines_by_account.get(account_id, []):
                running += line.debit - line.credit
                entries.append(
                    {
                        "date": line.entry.date.isoformat() if line.entry.date else "",
                        "label": line.label or "",
                        "debit": line.debit,
                        "credit": line.credit,
                        "balance": running,
                    }
                )
            period_debit = sum(e["debit"] for e in entries)
            period_credit = sum(e["credit"] for e in entries)
            account_list.append(
                {
                    **account_row(account),
                    "opening_balance": balance,
                    "entries": entries,
                    "period_debit": period_debit,
                    "period_credit": period_credit,
                    "closing_balance": balance + period_debit - period_credit,
                }
            )
        account_list.sort(key=lambda row: row["account_code"] or "")

        return {
            "date_from": self.date_from.isoformat(),
            "date_to": self.date_to.isoformat(),
            "company_name": self.company.name,
            "contact_name": self.contact.name,
            "accounts": account_list,
        }


class CashFlowStatementWizard(Model):
    """
    Cash Flow Statement - IAS 7 compliant (Indirect Method).

    Sections:
    - Operating Activities: Net profit + non-cash adjustments (depreciation, gain/loss on
      disposal of assets) + working capital changes
    - Investing Activities: Proceeds from disposals + other changes in fixed/non-current assets
    - Financing Activities: Changes in equity + non-current liabilities
    """

    _verbose_name = "Cash Flow Statement"
    _transient = True

    date_from = Date(
        description="From Date",
        required=True,
        default=lambda self: _fiscal_year_start_today(),
    )
    date_to = Date(
        description="To Date",
        required=True,
        default=lambda self: company_today(),
    )
    company = ManyToOne(
        "Company",
        related_name="cash_flow_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )
    comparison = Selection(
        choices=["None", "Previous Period", "Previous Year"],
        default="None",
        description="Comparison",
        hint="Adds columns for an earlier period and the change from it: the same number of days just before this period (Previous Period), or the same dates a year earlier (Previous Year).",
    )

    @Model.client_callable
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
                "disposal_gain_loss",
                "total_non_cash_adjustments",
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
            data["comparison_label"] = readable_date_range(prev_from, prev_to)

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
        await check_books(self.company)
        company_id = self.company.id
        period = posted_items(company_id, self.date_to, self.date_from)

        with as_company(company_id):
            movements = await account_balances(period)
            # Depreciation is a non-cash charge: it is added back to profit below, so the
            # other side of a depreciation entry — accumulated depreciation, an asset
            # account — must not ALSO count as an investing inflow. It did, and every
            # statement overstated the change in cash by the period's depreciation.
            depreciation_entries = [
                row["entry__id"]
                for row in await get_model("JournalEntryLine")
                .filter(period & Q(account__type="Depreciation"))
                .order_by()
                .annotate(n=Count("id"))
                .group_by("entry__id")
                .all()
            ]
            if depreciation_entries:
                non_cash = await account_balances(
                    period & Q(entry__id__in=depreciation_entries) & Q(account__type__in=list(BS_TYPES))
                )
                for account_id, (debit, credit) in non_cash.items():
                    moved_debit, moved_credit = movements[account_id]
                    movements[account_id] = (moved_debit - debit, moved_credit - credit)
            # A gain or loss on disposing of a long-term asset is not cash, and neither is a
            # sale on credit: only the money the buyer actually pays is an investing inflow,
            # in the period it is paid (`_disposal_cash_flows`).
            disposals = await _disposal_cash_flows(
                company_id, self.date_from, self.date_to, movements, set(depreciation_entries)
            )
            opening_debit, opening_credit = await total_balance(
                posted_items(company_id, self.date_from - timedelta(days=1)) & Q(account__type="Bank and Cash")
            )
            accounts = await accounts_by_id(movements)
        opening_cash = opening_debit - opening_credit
        rows = [
            {
                **account_row(accounts[account_id]),
                "account_type": accounts[account_id].type,
                "period_debit": debit,
                "period_credit": credit,
            }
            for account_id, (debit, credit) in movements.items()
        ]
        rows.sort(key=lambda row: (row["account_type"], row["account_code"] or ""))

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
        disposal_proceeds = disposals.proceeds
        if disposal_proceeds:
            investing_items.append(
                {"label": "Proceeds from Disposal of Assets", "amount": disposal_proceeds}
            )
            total_investing += disposal_proceeds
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

        # A gain is taken back out of profit and a loss added back: neither moved cash.
        disposal_adjustment = -disposals.result
        total_non_cash = total_depreciation + disposal_adjustment
        cash_from_operations = net_profit + total_non_cash + total_working_capital
        net_change = cash_from_operations + total_investing + total_financing
        closing_cash = opening_cash + cash_change

        return {
            "date_from": self.date_from.isoformat(),
            "date_to": self.date_to.isoformat(),
            "company_name": self.company.name,
            # Operating Activities
            "net_profit": net_profit,
            "depreciation_items": depreciation_items,
            "total_depreciation": total_depreciation,
            "disposal_gain_loss": disposal_adjustment,
            "total_non_cash_adjustments": total_non_cash,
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
            # Non-cash investing and financing transactions (IAS 7.43): left out of the
            # activities above, disclosed beside them.
            "non_cash_disposal_receivable": disposals.still_owed,
            "non_cash_disposal_offset": disposals.offset,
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
        default=lambda self: _fiscal_year_start_today(),
    )
    date_to = Date(
        description="To Date",
        required=True,
        default=lambda self: company_today(),
    )
    company = ManyToOne(
        "Company",
        related_name="tax_return_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    @Model.client_callable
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

    async def _tax_basis_on(self, day):
        """The basis the company's return counted tax on, on `day`."""
        current = "Invoice Basis"
        for effective_from, basis in await get_model("TaxBasisChange").history(self.company.id):
            if effective_from <= day:
                current = basis
        return current

    async def _tax_positions(self, by_region=False, by_component=False):
        """The period's posted tax items, one row per tax and journal type — the one reading
        both the return and its statutory boxes are built from.

        Each row's `side` is where the return puts it: the side its poster stated on the
        line (`tax_side` — an expense's reclaimable tax on the Miscellaneous journal says
        Purchase), else the journal's own (Sale/Purchase), else none — tax booked by hand on
        another journal, shown as an adjustment. Its `tax_amount` is signed as the return
        reads it: collected tax (credit − debit) on the sales side, reclaimable tax (debit −
        credit) on the purchase side; with no side, by what the tax applies to. Its `base` is signed by the document:
        a credit or debit note's base is negative, so it REDUCES the period's taxable sales
        or purchases. (It was stored positive and added, so a return showed a refunded sale
        twice over — once sold, once refunded.)

        `by_region` also splits each row by the establishment that made it — the journal's
        Establishment, else the company's state — as `region` (an ISO 3166-2 code, or None
        where neither is set), for a return whose boxes are regional parts.

        `by_component` also splits each row by the component of its tax the line booked
        (`component`: CGST or SGST of an Indian GST, else None), for a return with a column
        for each.

        A share of a tax the business keeps rather than owes (`TaxDistribution.kept` — a
        flat-rate farmer's flat-rate input tax) adds its base and nothing else: it was
        charged and booked, but it is not owed, so it is neither a box's amount nor part of
        the net payable.
        """
        await self.fetch_related("company")
        await check_books(self.company)
        company_id = self.company.id
        grouping = ["tax__id", "entry__journal__type", "tax_side", "tax_kept"]
        if by_region:
            grouping.append("entry__journal__establishment_state__code")
            await self.company.fetch_related("state")
        if by_component:
            grouping.append("tax_component")
        history = await get_model("TaxBasisChange").history(company_id)
        with as_company(company_id):
            if any(basis == "Cash Basis" for _on, basis in history):
                rows = await self._cash_basis_tax_rows(company_id, grouping, history)
            else:
                rows = await (
                    get_model("JournalEntryLine")
                    .filter(posted_items(company_id, self.date_to, self.date_from) & Q(tax__isnotnull=True))
                    .order_by()
                    .annotate(base=Sum("tax_base"), debit=Sum("debit"), credit=Sum("credit"))
                    .group_by(*grouping)
                    .all()
                )
            with elevate():
                taxes = {
                    tax.id: tax
                    for tax in await get_model("Tax")
                    .filter(id__in=list({row["tax__id"] for row in rows}))
                    .prefetch_related(
                        "tax_box", "base_box", "self_assessed_box", "self_assessed_base_box",
                        "distribution_lines", "distribution_lines__tax_box",
                        "distribution_lines__base_box", "distribution_lines__self_assessed_box",
                    )
                    .all()
                }
        merged = {}
        for row in rows:
            tax = taxes[row["tax__id"]]
            journal_type = row["entry__journal__type"]
            side = row.get("tax_side") or (journal_type if journal_type in ("Sale", "Purchase") else None)
            sign_side = side or tax.applies_on
            # A kept share is not owed: its amount reaches neither a box nor the net payable.
            liability = 0.0 if row.get("tax_kept") else float(row.get("credit") or 0.0) - float(row.get("debit") or 0.0)
            component = row.get("tax_component") if by_component else None
            region = (
                (
                    row.get("entry__journal__establishment_state__code")
                    or (self.company.state.code if self.company.state else None)
                )
                if by_region
                else None
            )
            # The kept and the owed shares of one tax are one position.
            key = (tax.id, journal_type, side, component, region)
            position = merged.get(key)
            if position is None:
                position = merged[key] = {
                    "tax": tax,
                    "journal_type": journal_type,
                    "side": side,
                    "base": 0.0,
                    "tax_amount": 0.0,
                    "liability": 0.0,
                    "component": component,
                    "region": region,
                }
            position["base"] += float(row.get("base") or 0.0)
            # Collected tax adds to what is owed; reclaimable tax is owed back.
            position["tax_amount"] += -liability if sign_side == "Purchase" else liability
            position["liability"] += liability
        positions = list(merged.values())
        positions.sort(key=lambda p: (p["journal_type"] or "", p["tax"].name or ""))
        return positions

    async def _cash_basis_tax_rows(self, company_id, grouping, history):
        """The period's tax items for a company that has used the cash basis, in the same rows
        the invoice basis reads. `history` is its TaxBasisChange list, oldest first.

        A document — an entry with a receivable or payable item — takes the basis in force on
        its own date, and keeps it:
        - on the invoice basis its tax counts when it is dated, and settling it later adds
          nothing, so moving to the cash basis never reports it twice;
        - on the cash basis its tax counts as it is SETTLED, each settlement dated in the period
          reporting its share of the document's total (a part-payment reports part; a credit
          note matched to its invoice settles both there, so they net out) — until the company
          moves back to the invoice basis, when whatever is still unsettled becomes due on that
          day and later settlements add nothing.
        Tax on an entry with nothing to settle (a sale paid on the spot, tax booked by hand)
        counts on its own date. Amounts are in the company's currency, which settlements and
        journal items are both measured in."""
        JournalEntryLine = get_model("JournalEntryLine")
        await self.fetch_related("company__currency")
        currency = self.company.currency
        Reconciliation = get_model("Reconciliation")
        settleable = Q(account__type__in=["Receivable", "Payable"])
        sums = {"base": Sum("tax_base"), "debit": Sum("debit"), "credit": Sum("credit")}

        def basis_on(day):
            current = "Invoice Basis"
            for effective_from, basis in history:
                if effective_from <= day:
                    current = basis
            return current

        def back_to_invoice_after(day):
            """The day a cash-basis document's unsettled tax falls due: the first move to the
            invoice basis after it was dated, or None."""
            for effective_from, basis in history:
                if effective_from > day and basis == "Invoice Basis":
                    return effective_from
            return None

        async def document_totals(entry_ids):
            """{entry: its receivable/payable total} — the entries in `entry_ids` that are documents."""
            totals = {}
            if entry_ids:
                for row in await (
                    JournalEntryLine.filter(Q(entry__id__in=list(entry_ids)) & settleable)
                    .order_by()
                    .annotate(debit=Sum("debit"), credit=Sum("credit"))
                    .group_by("entry__id")
                    .all()
                ):
                    totals[row["entry__id"]] = abs(float(row.get("debit") or 0.0) - float(row.get("credit") or 0.0))
            return totals

        async def settled(where):
            """[(entry, date, amount)] of the settlements matching `where`, per document side."""
            matches = await Reconciliation.filter(Q(debit_line__company__id=company_id) & where).all()
            line_ids = {m.debit_line_id for m in matches} | {m.credit_line_id for m in matches}
            if not line_ids:
                return []
            entry_of = {
                line.id: line.entry_id
                for line in await JournalEntryLine.filter(
                    Q(id__in=list(line_ids)) & settleable & Q(entry__state="Posted")
                ).all()
            }
            return [
                (entry_of[line_id], m.date, float(m.amount or 0.0))
                for m in matches
                for line_id in (m.debit_line_id, m.credit_line_id)
                if line_id in entry_of
            ]

        async def tax_rows(entry_ids):
            if not entry_ids:
                return []
            return await (
                JournalEntryLine.filter(
                    Q(company__id=company_id) & Q(entry__state="Posted") & Q(tax__isnotnull=True)
                    & Q(entry__id__in=list(entry_ids))
                )
                .order_by()
                .annotate(**sums)
                .group_by("entry__id", *grouping)
                .all()
            )

        merged = {}

        def add(row, factor):
            if is_zero(factor, digits=6):  # a share of a document, not money
                return
            key = tuple(row.get(name) for name in grouping)
            target = merged.setdefault(key, {"base": 0.0, "debit": 0.0, "credit": 0.0})
            for name in ("base", "debit", "credit"):
                target[name] += float(row.get(name) or 0.0) * factor

        # 1. What is dated in the period: entries with nothing to settle, and documents dated
        #    on the invoice basis, count in full.
        period_rows = await (
            JournalEntryLine.filter(posted_items(company_id, self.date_to, self.date_from) & Q(tax__isnotnull=True))
            .order_by()
            .annotate(**sums)
            .group_by("entry__id", "entry__date", *grouping)
            .all()
        )
        period_documents = await document_totals({row["entry__id"] for row in period_rows})
        for row in period_rows:
            if row["entry__id"] not in period_documents or basis_on(row["entry__date"]) == "Invoice Basis":
                add(row, 1.0)

        # 2. Cash-basis documents settled in the period: each settlement's share — unless the
        #    company had moved back to the invoice basis by then, which made it all due earlier.
        in_period = await settled(Q(date__gte=self.date_from) & Q(date__lte=self.date_to))
        entry_ids = {entry_id for entry_id, _on, _amount in in_period}
        dates = {}
        if entry_ids:
            dates = {e.id: e.date for e in await get_model("JournalEntry").filter(id__in=list(entry_ids)).all()}
        totals = await document_totals(entry_ids)
        share = defaultdict(float)
        for entry_id, on, amount in in_period:
            dated = dates.get(entry_id)
            total = totals.get(entry_id)
            if dated is None or not total or money_is_zero(total, currency) or basis_on(dated) != "Cash Basis":
                continue
            due = back_to_invoice_after(dated)
            if due is None or on < due:
                share[entry_id] += amount / total
        for row in await tax_rows(set(share)):
            add(row, min(1.0, share[row["entry__id"]]))

        # 3. A move back to the invoice basis inside the period: the cash-basis documents still
        #    unsettled that day have their remaining tax fall due on it.
        for index, (effective_from, basis) in enumerate(history):
            if basis != "Invoice Basis" or not (self.date_from <= effective_from <= self.date_to):
                continue
            window_start = None
            for earlier_from, earlier_basis in history[:index]:
                if earlier_basis == "Cash Basis":
                    window_start = window_start or earlier_from
                else:
                    window_start = None
            if window_start is None:
                continue
            candidates = await (
                JournalEntryLine.filter(
                    Q(company__id=company_id) & Q(entry__state="Posted") & settleable
                    & Q(entry__date__gte=window_start) & Q(entry__date__lt=effective_from)
                )
                .order_by()
                .annotate(debit=Sum("debit"), credit=Sum("credit"))
                .group_by("entry__id")
                .all()
            )
            window_totals = {
                row["entry__id"]: abs(float(row.get("debit") or 0.0) - float(row.get("credit") or 0.0))
                for row in candidates
            }
            if not window_totals:
                continue
            paid = defaultdict(float)
            for entry_id, _on, amount in await settled(Q(date__lt=effective_from)):
                if entry_id in window_totals:
                    paid[entry_id] += amount
            remaining = {
                entry_id: max(0.0, 1.0 - paid[entry_id] / total)
                for entry_id, total in window_totals.items()
                if total and not money_is_zero(total, currency)
            }
            for row in await tax_rows({e for e, r in remaining.items() if not is_zero(r, digits=6)}):
                add(row, remaining[row["entry__id"]])

        return [{**dict(zip(grouping, key)), **amounts} for key, amounts in merged.items()]

    async def compute_box_report(self, localization_id):
        """The period's tax positions summed into a fiscal localization's statutory return
        boxes (e.g. UK VAT100). A leaf box adds up the tax amounts and bases of the taxes
        mapped to it — signed, so a refund reduces its box; a derived box evaluates its
        formula over the boxes before it. `localization_id` is the l10n_* Module selected
        for the company. Returns an ordered list of {code, name, value}; empty if the
        localization has no boxes configured."""
        if not localization_id:
            return []
        boxes = await get_model("TaxReportBox").filter(localization=localization_id).order_by("sequence ASC").all()
        if not boxes:
            return []

        box_ids = {box.id for box in boxes}
        values = {box.code: 0.0 for box in boxes}
        # A return is filed in the company's currency, to that currency's own minor unit: the
        # Bahraini, Omani and Kuwaiti dinar have three decimals (fils/baisa), and a box rounded
        # to two would put a figure on the filing that the books do not hold.
        await self.company.fetch_related("currency")
        currency = self.company.currency
        # A box with regional parts passes each amount on to the part for the region of the
        # establishment that made it, and keeps the total itself.
        parts = {}
        by_id = {box.id: box for box in boxes}
        for box in boxes:
            if box.parent_id and box.region_code:
                parts.setdefault(box.parent_id, {})[box.region_code.upper()] = box

        def add(box, amount, region):
            if box.negate:
                amount = -amount
            values[box.code] += amount
            # A part with no region is a subset of its parent, and counts there too.
            if box.parent_id and not box.region_code and box.parent_id in by_id:
                values[by_id[box.parent_id].code] += amount
            if box.id not in parts or money_is_zero(amount, currency):
                return
            part = parts[box.id].get((region or "").upper())
            if part is None:
                raise UserError(
                    t(
                        "Box {code} of the tax return is reported by region, and supplies of "
                        "{company} have none it can be filed under. Set the state on the "
                        "company's address, or the Establishment on the journal they were "
                        "posted in.",
                        code=box.code,
                        company=self.company.display_name,
                    )
                )
            values[part.code] += amount

        for position in await self._tax_positions(by_region=bool(parts), by_component=True):
            tax = position["tax"]
            # Two jurisdictions can reuse a box code, so a tax lands in a box by the box's
            # IDENTITY, never its code.
            # A self-assessed tax's owed half is booked on the SALES side of the return, so
            # it lands in the boxes for tax owed; its recoverable half reads as usual.
            owed = tax.self_assessed and position["side"] == "Sale"
            amount_box = tax.self_assessed_box if owed else tax.tax_box
            # A component with a box of its own (CGST, SGST) reports there instead.
            component = next(
                (
                    line for line in (tax.distribution_lines or [])
                    if position["component"] and line.tax_component == position["component"]
                ),
                None,
            )
            if component is not None:
                amount_box = (component.self_assessed_box if owed else component.tax_box) or amount_box
            base_box = tax.self_assessed_base_box if owed else tax.base_box
            # A component that is a share of the purchase reports its share of the base
            # beside its tax (claimed and not claimed); one levied on all of it does not.
            if component is not None and not owed and component.base_box:
                base_box = component.base_box
            if amount_box and amount_box.id in box_ids:
                add(amount_box, position["tax_amount"], position["region"])
            if base_box and base_box.id in box_ids:
                add(base_box, position["base"], position["region"])

        await self._add_balance_boxes(boxes, values, add)

        result = []
        for box in boxes:
            if box.formula:
                # Box formulas reference earlier boxes as B<code>; evaluated by the
                # sandboxed AST evaluator (no eval, no builtins, no attribute access). A
                # formula that can't be worked out stops the return: a box quietly
                # reading 0 is a wrong figure on a filing.
                ns = {f"B{code}": round_money(val, currency) for code, val in values.items()}
                try:
                    values[box.code] = round_money(float(safe_eval(box.formula, ns)), currency)
                except Exception as exc:
                    raise UserError(
                        t(
                            "Box {code} of the tax return can't be worked out from its formula '{formula}'.",
                            code=box.code,
                            formula=box.formula,
                        )
                    ) from exc
            if box.whole_units:
                # Whole units, as the box's authority reaches them: the UK's Boxes 6-9 drop
                # the pence (toward zero); Ireland's VAT3 rounds to the nearest euro, a half
                # going away from zero. The value is first settled to the currency's own
                # digits, so float noise can't push 10.4999… below a half.
                settled = round_money(values[box.code], currency)
                if box.whole_units_rounding == "Round to Nearest":
                    values[box.code] = round_float(settled, digits=0)
                else:
                    values[box.code] = float(math.trunc(settled))
            value = round_money(values[box.code], currency)
            row = {"code": box.code, "name": box.name, "value": value}
            if box.yes_no:
                row["answer"] = t("Yes") if not money_is_zero(value, currency) else t("No")
            result.append(row)
        return result

    async def _add_balance_boxes(self, boxes, values, add):
        """Fill the boxes a return takes from the books, not from tax: each one's period
        balance (credit − debit, as income reads) of the accounts playing its roles and of its
        account types, in the company's currency, by entry date — realised amounts only, so a
        currency revaluation (and its reversal) is left out."""
        balance_boxes = [box for box in boxes if box.balance_account_roles or box.balance_account_types]
        if not balance_boxes:
            return
        company_id = self.company.id
        Account = get_model("Account")
        for box in balance_boxes:
            account_ids = set()
            for role in [r.strip() for r in (box.balance_account_roles or "").split(",") if r.strip()]:
                account = await Account.resolve_role(role, company_id=company_id, required=False)
                if account is not None:
                    account_ids.add(account.id)
            # Realised amounts only: a revaluation's gain or loss moved no money.
            where = posted_items(company_id, self.date_to, self.date_from) & Q(entry__unrealized_revaluation=False)
            types = [k.strip() for k in (box.balance_account_types or "").split(",") if k.strip()]
            if types and account_ids:
                where &= Q(account__type__in=types) | Q(account__id__in=list(account_ids))
            elif types:
                where &= Q(account__type__in=types)
            elif account_ids:
                where &= Q(account__id__in=list(account_ids))
            else:
                continue
            with as_company(company_id):
                debit, credit = await total_balance(where)
            balance = credit - debit
            add(box, abs(balance) if box.balance_absolute else balance, None)

    async def _get_report_data(self):
        """Output tax (the sales side), input tax (the purchase side — including reclaimable
        tax a line declared as such on another journal, an employee expense's) and tax posted
        by hand on any other journal — surfaced as adjustments rather than dropped — for the
        period. The
        net payable is every tax item's liability together (credits raise it, debits lower
        it). Amounts and bases are in the company's currency, the basis a return is filed
        in."""
        positions = await self._tax_positions()
        company_id = self.company.id

        output_lines, input_lines, other_lines = [], [], []
        for position in positions:
            line = {
                "tax_name": position["tax"].name,
                "rate": float(position["tax"].rate),
                "base": position["base"],
                "tax_amount": position["tax_amount"],
            }
            if position["side"] == "Sale":
                output_lines.append(line)
            elif position["side"] == "Purchase":
                input_lines.append(line)
            else:
                other_lines.append({**line, "tax_amount": position["liability"], "journal_type": position["journal_type"]})

        total_output_tax = sum(line["tax_amount"] for line in output_lines)
        total_input_tax = sum(line["tax_amount"] for line in input_lines)
        total_other_tax = sum(line["tax_amount"] for line in other_lines)
        net_tax_payable = sum(position["liability"] for position in positions)

        # Informational: is the period already locked for tax edits?
        tax_lock_date = await get_app_config("tax_lock_date", company_id)

        # Statutory return boxes (e.g. UK VAT100) for the company's fiscal localization —
        # set when a localization installs and per company in Settings. Localization-
        # agnostic when none is set or it has no box layout.
        statutory_label = None
        localization_id = await get_model("CompanyConfig").get_value("fiscal_localization", company_id)
        statutory_boxes = await self.compute_box_report(localization_id)
        if statutory_boxes:
            module = await get_model("Module").filter(id=localization_id).first()
            statutory_label = module.name if module else None

        return {
            "tax_basis": await self._tax_basis_on(self.date_to),
            "statutory_label": statutory_label,
            "statutory_boxes": statutory_boxes,
            "date_from": self.date_from.isoformat(),
            "date_to": self.date_to.isoformat(),
            "company_name": self.company.name,
            "output_lines": output_lines,
            "input_lines": input_lines,
            "other_lines": other_lines,
            "total_output_base": sum(line["base"] for line in output_lines),
            "total_output_tax": total_output_tax,
            "total_input_base": sum(line["base"] for line in input_lines),
            "total_input_tax": total_input_tax,
            "total_other_tax": total_other_tax,
            "net_tax_payable": net_tax_payable,
            "tax_lock_date": tax_lock_date.isoformat() if tax_lock_date else None,
            "period_locked": bool(tax_lock_date and self.date_to <= tax_lock_date),
        }


async def _previous_month_start():
    first = (await company_today()).replace(day=1)
    return (first - timedelta(days=1)).replace(day=1)


async def _previous_month_end():
    return (await company_today()).replace(day=1) - timedelta(days=1)


# What each buyer-accounts treatment is on the list: goods supplied free of VAT, or a
# service the customer reverse-charges.
_EC_SALES_KINDS = {"Intra-Community Supply": "Goods", "Reverse Charge": "Services"}


class EcSalesListWizard(Model):
    """EC Sales List — every supply to a VAT-registered business in another EU country.

    The recapitulative statement each member state requires beside the VAT return (the
    German Zusammenfassende Meldung, the French État récapitulatif, the Portuguese
    Declaração Recapitulativa): per customer VAT number, the goods supplied to them free of
    VAT as intra-community supplies, and the services they reverse-charge. The tax
    authorities cross-check it against the customer's own return, so it must agree with
    the books to the cent.

    Read from the ledger, like the tax return: the tax lines posted for taxes treated as an
    intra-community supply (goods) or reverse charge (services), on the sales side, whose
    customer is in ANOTHER EU country — a domestic reverse charge (construction, scrap) is
    reverse charge too but is not listed. Amounts are the taxable base in the company's
    currency; a credit note's base is negative and reduces the customer's line.
    """

    _verbose_name = "EC Sales List"
    _transient = True

    date_from = Date(
        description="From Date",
        required=True,
        default=lambda self: _previous_month_start(),
    )
    date_to = Date(
        description="To Date",
        required=True,
        default=lambda self: _previous_month_end(),
    )
    company = ManyToOne(
        "Company",
        related_name="ec_sales_list_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    @Model.client_callable
    async def action_generate_report(self):
        """Generate the EC Sales List PDF report."""
        data = await self._get_report_data()
        report_action = await get_model("ReportAction").filter(identifier="ec_sales_list_report").first()
        if not report_action:
            raise UserError(t("EC Sales List report template not found"))
        return {
            "type": "report",
            "report_id": report_action.id,
            "model": "EcSalesListWizard",
            "report_data": data,
        }

    async def _get_report_data(self):
        await self.fetch_related("company", "company__currency")
        await check_books(self.company)
        company_id = self.company.id
        home_country_id = self.company.country_id
        with as_company(company_id):
            side = Q(tax_side="Sale") | (Q(tax_side__isnull=True) & Q(entry__journal__type="Sale"))
            rows = await (
                get_model("JournalEntryLine")
                .filter(
                    posted_items(company_id, self.date_to, self.date_from)
                    & Q(tax__vat_category__in=list(_EC_SALES_KINDS))
                    & side
                )
                .order_by()
                .annotate(base=Sum("tax_base"))
                .group_by("contact__id", "tax__vat_category")
                .all()
            )
        eu = await get_model("CountryGroup").filter(identifier="country_group_eu").prefetch_related("countries").first()
        eu_ids = {country.id for country in (eu.countries if eu else [])}
        with elevate():
            contacts = {
                contact.id: contact
                for contact in await get_model("Contact")
                .filter(id__in=list({row["contact__id"] for row in rows if row["contact__id"]}))
                .prefetch_related("country")
                .include_archived()
                .all()
            }

        lines = {}
        missing = []
        for row in rows:
            contact = contacts.get(row["contact__id"])
            country = contact.country if contact else None
            if country is None or country.id not in eu_ids or country.id == home_country_id:
                continue
            number = country.vat_identifier(contact.tax_number)
            kind = _EC_SALES_KINDS[row["tax__vat_category"]]
            key = (number or f"#{contact.id}", kind)
            line = lines.setdefault(key, {
                "vat_number": number,
                "country_code": country.vat_prefix(),
                "customer": contact.display_name,
                "kind": kind,
                "amount": 0.0,
            })
            line["amount"] += float(row.get("base") or 0.0)
            if not number and contact.display_name not in missing:
                missing.append(contact.display_name)

        currency = self.company.currency
        result = []
        for line in sorted(lines.values(), key=lambda l: (l["country_code"], l["vat_number"], l["kind"])):
            line["amount"] = round_money(line["amount"], currency)
            if not money_is_zero(line["amount"], currency):
                result.append(line)
        return {
            "date_from": self.date_from.isoformat(),
            "date_to": self.date_to.isoformat(),
            "company_name": self.company.name,
            "company_vat_number": self.company.tax_number or "",
            "lines": result,
            "total_goods": round_money(sum(l["amount"] for l in result if l["kind"] == "Goods"), currency),
            "total_services": round_money(sum(l["amount"] for l in result if l["kind"] == "Services"), currency),
            "missing_vat_numbers": missing,
        }
