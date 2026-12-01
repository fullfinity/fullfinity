# SPDX-License-Identifier: Apache-2.0
"""HR Expense data migrations — hooks referenced by this module's schema-change ledger
(schema_changes.yaml). Each hook takes ``env`` and is a no-op where it doesn't apply, so it
replays safely once per database via the id clock."""

import logging

from fullfinity.engine.base import elevate

logger = logging.getLogger(__name__)


async def add_year_to_expense_report_pattern(env):
    """Put the year into the expense report reference, which resets on it.

    The sequence shipped as ``EXP/`` with a Yearly reset. A reset keeps a separate counter
    per period, so the first report of every year formatted identically as EXP/00001 —
    against a unique ``report_ref``. The failure lands on 1 January, when the counter
    restarts and the year's first report collides with the previous year's first.

    The seed is ``apply_once``, so correcting the data file fixes only NEW databases.
    Existing ones are corrected here.

    Narrow for the same reason as its sibling in hr_contract: it repairs the row only while
    it still looks exactly like what we shipped. A customer who set their own prefix has
    adopted the numbering scheme, and it is not ours to rewrite.
    """
    Sequence = env.model_cache.get("Sequence")
    if Sequence is None:
        return
    shipped = await Sequence.filter(
        identifier="hr_expense_sequence", prefix="EXP/", reset_frequency="Yearly"
    ).first()
    if not shipped:
        return
    # Written with the "-" separator every shipped sequence uses; the prefix
    # MATCHED above stays "EXP/", because that is what an existing database
    # carries and is exactly what identifies the row as still ours.
    await shipped.update(prefix="EXP-%(year)s-")
    logger.info(
        "Expense report sequence now carries the year (EXP-<year>-00001) — a Yearly reset "
        "re-issued the same reference every January without it."
    )


async def rate_open_foreign_expenses(env):
    """Give every expense still awaiting posting the exchange rate of the day it was spent.

    Expenses used to carry no rate at all, and posting booked a foreign receipt at par. A
    draft re-reads its rate when it is edited or submitted, but a report that is already
    Submitted or Approved is frozen — nothing will look its rate up before it posts. Those
    lines are rated here, from the CurrencyRate history on their own date. A line whose rate
    is not on file is left as it was and logged: inventing a number would be the very bug.
    """
    Expense = env.model_cache.get("Expense")
    CurrencyRate = env.model_cache.get("CurrencyRate")
    if Expense is None or CurrencyRate is None:
        return
    lines = await Expense.filter(
        report__state__in=["Submitted", "Approved"]
    ).prefetch_related("company").all()
    rated = 0
    for line in lines:
        if not (line.company and line.currency_id) or line.currency_id == line.company.currency_id:
            continue
        rate = await CurrencyRate.get_rate(
            line.currency_id, line.company_id, line.date, required=False
        )
        if rate is None:
            logger.warning(
                "Expense %s: no exchange rate on file for its date — left unrated; reset its "
                "report to draft and add the rate before posting.", line.id,
            )
            continue
        # The report is frozen for users; repairing its stored rate is a system write.
        with elevate():
            await Expense.update([line], exchange_rate=rate)
        rated += 1
    if rated:
        logger.info("Rated %s foreign-currency expenses awaiting posting.", rated)
