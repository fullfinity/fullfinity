# SPDX-License-Identifier: Apache-2.0
"""Reading the books — the one way an accounting report reads posted journal items.

A plain helper module (kept out of model discovery by its leading underscore), shared by
the invoicing report wizards and the custom financial-report engine so the two can't
answer "what is this account's balance" differently.
"""
from fullfinity.engine.base import *
from fullfinity.engine.Q import Sum
from fullfinity.engine.utils import money_is_zero

from .account import ACCOUNT_TYPES


# ── Reading the books ─────────────────────────────────────────────────────────────────────
#
# Every report here reads the posted journal items of ONE company through the ORM, so it
# shows only what the reader may open, in that company's own currency and with its own
# account codes. They used to run raw SQL with the company optional: left blank, a report
# added every company's ledger together — amounts in different currencies summed as plain
# numbers, including companies the reader had no access to. A view across companies is
# consolidation's job, which translates each currency first.

# A profit-and-loss account's balance is a YEAR's result: it starts from zero at each fiscal
# year start, and what it held before is earlier years' profit — retained earnings.
PL_TYPES = ("Income", "Other Income", "Cost of Revenue", "Expense", "Depreciation", "Finance Cost")
BS_TYPES = tuple(t_ for t_ in ACCOUNT_TYPES if t_ not in PL_TYPES)


async def check_books(company):
    """The company a report reads, refused unless the reader may open it — the same read of
    the Company record the rest of the app makes, so a report can't reach a company the
    company switcher wouldn't offer."""
    if not company or not await get_model("Company").filter(id=company.id).exists():
        raise AccessError(t("Choose a company you have access to."))


def posted_items(company_id, date_to, date_from=None):
    """Posted journal items of one company, dated up to `date_to` (and from `date_from`)."""
    where = Q(company__id=company_id) & Q(entry__state="Posted") & Q(entry__date__lte=date_to)
    if date_from is not None:
        where &= Q(entry__date__gte=date_from)
    return where


async def account_balances(where, *groups):
    """{key: (debit, credit)} of the journal items matching `where`, per account unless other
    `groups` are named (a tuple key for several). Debit and credit are in the company's own
    currency, so within one company they add up as plain numbers."""
    groups = groups or ("account__id",)
    rows = await (
        get_model("JournalEntryLine")
        .filter(where)
        .order_by()
        .annotate(debit=Sum("debit"), credit=Sum("credit"))
        .group_by(*groups)
        .all()
    )
    result = {}
    for row in rows:
        key = row[groups[0]] if len(groups) == 1 else tuple(row[g] for g in groups)
        result[key] = (float(row.get("debit") or 0.0), float(row.get("credit") or 0.0))
    return result


async def total_balance(where):
    """(debit, credit) of every journal item matching `where`, together — `where` names one
    company, so this is a single group."""
    values = list((await account_balances(where, "company__id")).values())
    return values[0] if values else (0.0, 0.0)


async def open_items_as_of(company_id, as_of, account_type, contact_id=None):
    """[(journal item, residual)] — the items of one company's `account_type` account
    ("Receivable" or "Payable") that were OPEN at the end of `as_of`, with what was still
    open on each that day, signed (debit positive). THE answer a statement or an aged
    balance as of a date reads; one contact's when `contact_id` is given, else every
    contact's.

    An item's stored residual is TODAY's: a payment received after `as_of` has already
    settled it. So the residual is rebuilt from the matches that had happened by then — a
    match counts only when it is dated on or before `as_of` and both items it settles are
    too. A statement dated last month used to show this month's residuals: an invoice paid
    since vanished from it, and the balance it printed was never the balance on its date.
    """
    Line = get_model("JournalEntryLine")
    Reconciliation = get_model("Reconciliation")
    scope = posted_items(company_id, as_of) & Q(account__type=account_type)
    scope &= Q(contact__id=contact_id) if contact_id else Q(contact__isnotnull=True)

    # Matches that had not happened yet on `as_of`: the items they settle may be closed
    # today and still have been open then.
    late = await Reconciliation.filter(
        Q(debit_line__company__id=company_id)
        & Q(debit_line__account__type=account_type)
        & (
            Q(date__gt=as_of)
            | Q(debit_line__entry__date__gt=as_of)
            | Q(credit_line__entry__date__gt=as_of)
        )
    ).all()
    reopened = {r.debit_line_id for r in late} | {r.credit_line_id for r in late}
    # Open = not settled, by the item's stored `reconciled` — which IS `money_is_zero` of its
    # residual in the company currency. A fixed 0.005 here closed a 4-fils dinar item and
    # kept a 0.4-yen one open, while the document's own status said the opposite.
    open_now = Q(reconciled=False) & (Q(amount_residual__gt=0) | Q(amount_residual__lt=0))
    if reopened:
        open_now |= Q(id__in=list(reopened))
    lines = await Line.filter(scope & open_now).prefetch_related("entry").all()
    if not lines:
        return []

    ids = [line.id for line in lines]
    counted = await Reconciliation.filter(
        (Q(debit_line__in=ids) | Q(credit_line__in=ids))
        & (Q(date__lte=as_of) | Q(date__isnull=True))
        & Q(debit_line__entry__date__lte=as_of)
        & Q(credit_line__entry__date__lte=as_of)
    ).all()
    matched = {line_id: 0.0 for line_id in ids}
    for match in counted:
        if match.debit_line_id in matched:
            matched[match.debit_line_id] -= match.amount
        if match.credit_line_id in matched:
            matched[match.credit_line_id] += match.amount

    with elevate():  # the residuals are in this company's currency
        company = await get_model("Company").filter(id=company_id).prefetch_related("currency").first()
    currency = company.currency if company else None
    result = []
    for line in lines:
        residual = line.debit - line.credit + matched[line.id]
        if not money_is_zero(residual, currency):
            result.append((line, residual))
    return result


async def accounts_by_id(ids):
    """{id: Account} for accounts the report's lines post to. Read inside the report's
    company, so each shows that company's own code and name; elevated, because an account
    is readable to whoever may read the lines that post to it — a balance must never be
    dropped for want of its account's name."""
    if not ids:
        return {}
    with elevate():
        accounts = await get_model("Account").filter(id__in=list(ids)).all()
    return {account.id: account for account in accounts}


def account_row(account):
    return {
        "account_id": account.id,
        "account_code": account.display_code or account.code,
        "account_name": account.display_name or account.name,
    }


def retained_earnings_label():
    return t("Retained Earnings")


# ── What the books keep ───────────────────────────────────────────────────────────────────

# The states in which a booking or a numbered document is part of the books for good. A
# cancelled one stays too: its cancellation is a trace that has to remain readable.
KEPT_STATES = ("Posted", "Cancelled")


async def kept_by_the_books(model_name: str, **lookup) -> bool:
    """Whether any record of `model_name` matching `lookup`, in ANY company, exists — the
    check behind refusing to delete a record the books still name.

    A booking is kept as it was made for as long as the law keeps the books, so the records
    it names must outlive it: deleting a tax or a contact a posted item names would blank
    (`SET NULL`) or drop (`CASCADE`) that link on the booking, changing it silently. A
    shared tax or contact is named by every company's books, so each company is asked in
    turn (`as_company`) rather than only the acting one. Elevated: whether the books name a
    record is a fact about them, not something the caller's access decides."""
    Model_ = get_model(model_name)
    with elevate():
        companies = await get_model("Company").filter().all()
        for company in companies:
            with as_company(company.id):
                if await Model_.filter(**lookup).exists():
                    return True
    return False
