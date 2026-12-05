# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Accounting data migrations — hooks referenced by `data` entries in schema_changes.yaml."""

import logging

from fullfinity.engine.base import get_model

logger = logging.getLogger(__name__)

_SHIPPED_RETAINED_LABEL = "Retained Earnings (Current Year)"
_SHIPPED_GROUP_NAME = "Retained Earnings (Current Year)"


async def split_balance_sheet_earnings(env):
    """The shipped Balance Sheet's equity splits profit at the FISCAL year start.

    Its one line "Retained Earnings (Current Year)" summed every year's profit to the report
    date — correct in total, wrong in name and missing the split a balance sheet shows. Now
    "Retained Earnings" covers earlier fiscal years and "Current Year Earnings" the current
    one (`FinancialReportLine.period`).

    The two lines must change TOGETHER: an old all-years line beside the new current-year
    line counts this year's profit twice. The upgrade's data load creates the new line on
    its own (a new identifier), so this hook always narrows the old line, and creates the
    new one itself if the data load has not yet — whichever runs first, the report balances.
    Labels are renamed only where they are still the shipped text; a customer's wording stays.
    Idempotent.
    """
    Line = get_model("FinancialReportLine")
    retained = await Line.filter(identifier="bs_line_retained_earnings").first()
    if retained is None:
        return  # no seeded Balance Sheet in this database

    vals = {}
    if (retained.period or "Report Period") == "Report Period":
        vals["period"] = "Earlier Fiscal Years"
    if retained.label == _SHIPPED_RETAINED_LABEL:
        vals["label"] = "Retained Earnings"
    if vals:
        await retained.update(**vals)

    if not await Line.filter(identifier="bs_line_current_year_earnings").first():
        await Line.create(
            identifier="bs_line_current_year_earnings",
            report=retained.report_id,
            parent=retained.parent_id,
            label="Current Year Earnings",
            engine="Group",
            group=retained.group_id,
            period="Current Fiscal Year",
            sign=retained.sign,
            style=retained.style,
            show_total=retained.show_total,
            sequence=retained.sequence + 5,
            is_system=True,
        )

    group = await get_model("AccountGroup").filter(identifier="acc_group_retained_earnings").first()
    if group is not None and group.name == _SHIPPED_GROUP_NAME:
        await group.update(name="Profit and Loss Accounts")
    logger.info("Balance Sheet equity now splits current-year and retained earnings at the fiscal year start.")


async def lock_dates_per_company(env):
    """The Lock Date and Tax Lock Date became per-company settings.

    They were stored once for the whole database (a global parameter), so one company
    closing its year locked every company. A company-scoped setting no longer reads that
    parameter: left behind, every lock already set would silently lift on upgrade and closed
    books would take postings again. So the stored date moves to the company settings'
    database-wide default — every company keeps exactly the lock it had — and each company
    can now set its own. Idempotent: a default already there is kept, and the parameter is
    removed once carried over.
    """
    from datetime import date

    Params = get_model("Params")
    CompanyConfig = get_model("CompanyConfig")
    for name in ("fiscal_lock_date", "tax_lock_date"):
        for row in await Params.filter(name=name).all():
            raw = (row.value or "").strip()
            if raw and await CompanyConfig.get_value(name, None) is None:
                await CompanyConfig.set_value(name, date.fromisoformat(raw[:10]), None)
            await row.delete()


async def flag_revaluation_entries(env):
    """Mark the entries of currency revaluations posted before the flag existed (and their
    reversals) as unrealised, so return boxes read from the books leave them out — Singapore's
    GST F5 Box 3 takes realised exchange differences only. Raw SQL with literal names, so it
    keeps meaning the same after the models move on; idempotent."""
    result = await env.conn.execute(
        "UPDATE journalentry SET unrealized_revaluation = true "
        "WHERE unrealized_revaluation IS NOT TRUE AND id IN ("
        "SELECT revaluation_entry_id FROM currencyrevaluation WHERE revaluation_entry_id IS NOT NULL "
        "UNION SELECT reversal_entry_id FROM currencyrevaluation WHERE reversal_entry_id IS NOT NULL)"
    )
    logger.info("Flagged currency revaluation entries as unrealised: %s", result)


# The payment batch's records were named for SEPA, the one scheme it first served. Shipped
# identifiers are what the data load matches on, so renaming them in the files alone would
# load NEW records beside the old ones (the loader never removes what a module stops
# shipping): two Payment Batches menus, two copies of every inheriting view. Renaming the
# stored rows first lets the load find and update them in place.
_RENAMED_IDENTIFIERS = {
    "UiView": {
        "sepa_batch_payment_list_view": "payment_batch_payment_list_view",
        "sepa_batch_list_view": "payment_batch_list_view",
        "sepa_batch_form_view": "payment_batch_form_view",
        "sepa_batch_search_view": "payment_batch_search_view",
        "payment_form_sepa": "payment_form_bank_payments",
        "journal_form_sepa": "journal_form_vendor_payments",
    },
    "WindowAction": {"sepa_batch_action": "payment_batch_action"},
    "UiMenu": {"accounting_sepa_menu": "accounting_payment_batches_menu"},
    "ModelAccess": {
        "sepa_batch_user_access": "payment_batch_user_access",
        "sepa_batch_bookkeeper_access": "payment_batch_bookkeeper_access",
        "sepa_batch_admin_access": "payment_batch_admin_access",
    },
}


async def rename_payment_batch_identifiers(env):
    """Rename the stored SEPA-named records of the payment batch to their scheme-neutral
    identifiers, before the data load matches on them. Idempotent: a row is renamed only while
    it still has its old identifier and nothing holds the new one yet."""
    from fullfinity.engine.db import quote_identifier

    for model_name, renames in _RENAMED_IDENTIFIERS.items():
        table = quote_identifier(env.model_registry[model_name]["_table_name"])
        for old, new in renames.items():
            await env.conn.execute(
                f"UPDATE {table} SET identifier = $2 WHERE identifier = $1 "
                f"AND NOT EXISTS (SELECT 1 FROM {table} WHERE identifier = $2)",
                old, new,
            )


async def followup_notes_to_thread(env):
    """A follow-up's Notes field became notes on its thread.

    `FollowUpStatus.notes` could not be typed into (no role holds write access to a follow-up
    status — the follow-up run and its actions write it), and a single text box overwrote one
    remark with the next. Remarks are now notes on the record's thread. Whatever text a row
    still holds is posted there as one note, before the column is dropped (the next ledger
    entry). Raw SQL for the read, because the model no longer declares the field; idempotent —
    a carried row is cleared, and a database without the column has nothing to carry."""
    exists = await env.conn.fetchval(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'followupstatus' AND column_name = 'notes'"
    )
    if not exists:
        return
    rows = await env.conn.fetch(
        "SELECT id, notes FROM followupstatus WHERE notes IS NOT NULL AND btrim(notes) <> ''"
    )
    if not rows:
        return
    from html import escape

    Message = get_model("Message")
    await Message.create(
        [
            {
                "content": "<p>" + escape(row["notes"].strip()).replace("\n", "<br>") + "</p>",
                "message_type": "Note",
                "model": "FollowUpStatus",
                "document": row["id"],
            }
            for row in rows
        ]
    )
    await env.conn.execute(
        "UPDATE followupstatus SET notes = NULL WHERE id = ANY($1::int[])", [row["id"] for row in rows]
    )
    logger.info("Carried the notes of %d follow-ups onto their records' threads.", len(rows))


async def commissions_in_company_currency(env):
    """A commission is now held in its invoice's COMPANY currency (`Commission.currency`),
    the money the salesperson is paid in. It used to be held in the invoice's currency, so a
    commission on a euro invoice of a dollar company read as euros. Every amount on such a
    commission is put in the company's currency at the invoice's own exchange rate — the
    rate its journal entry was booked at, and the one new commissions are worked out at —
    rounded to the company currency's step; Net Payable is recomputed from the two it adds.

    A commission whose invoice is in its company's currency is untouched (its rate is 1).
    Runs once per database, by the ledger's clock: a second run would convert again, which
    is why it is a ledger entry and not an install hook. Raw SQL with literal names, so it
    keeps meaning the same after the models move on.
    """
    step = "COALESCE(NULLIF(cur.rounding, 0), 0.01)"

    def converted(column):
        return f"ROUND((c.{column} * d.exchange_rate / {step})::numeric) * {step}"

    result = await env.conn.execute(
        f"""
        UPDATE commission c SET
            base_amount = {converted("base_amount")},
            commission_amount = {converted("commission_amount")},
            adjustment = {converted("adjustment")},
            net_amount = {converted("commission_amount")} + {converted("adjustment")}
        FROM financialdocument d
        JOIN company co ON co.id = d.company_id
        JOIN currency cur ON cur.id = co.currency_id
        WHERE c.invoice_id = d.id
          AND d.currency_id IS NOT NULL
          AND d.currency_id <> co.currency_id
          AND d.exchange_rate > 0
          AND d.exchange_rate <> 1
        """
    )
    logger.info("Put commissions on foreign-currency invoices in company currency: %s", result)
