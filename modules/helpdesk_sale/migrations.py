# SPDX-License-Identifier: Apache-2.0
"""Helpdesk billing data migrations — hooks referenced by `data` ledger entries."""
import logging

logger = logging.getLogger(__name__)


async def migrate_helpdesk_timesheets(env):
    """Copy legacy HelpdeskTimesheet rows into the unified Timesheet table.

    HelpdeskTimesheet (its own `helpdesktimesheet` table) was folded into the shared
    `Timesheet` model: the ticket link now comes from base `helpdesk`, the billable
    flag / invoice line from `timesheet_invoicing`, and this module keeps only the
    contract + invoice flow. Every target column therefore exists (helpdesk_sale depends
    on both). Runs BEFORE the paired `delete_model` drops `helpdesktimesheet`.

    Idempotent: a no-op once `helpdesktimesheet` is gone (fresh DBs, or a second run).
    """
    conn = env.conn

    exists = await conn.fetchrow(
        "SELECT 1 FROM information_schema.tables WHERE table_name = 'helpdesktimesheet'"
    )
    if not exists:
        return  # fresh DB, or already migrated + dropped

    insert_cols = "user_id, date, hours, description, ticket_id, is_billable, invoice_line_id, invoiced"
    select_exprs = insert_cols
    # approval_state exists (NOT NULL) only when timesheet_approval is co-installed; the legacy
    # source has no such column. Fill it with 'Approved' so migrated time stays billable (it was
    # billable in the old model) instead of violating the not-null constraint.
    dst_approval = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'timesheet' AND column_name = 'approval_state'"
    )
    if dst_approval:
        insert_cols += ", approval_state"
        select_exprs += ", 'Approved'"
    await conn.execute(f"INSERT INTO timesheet ({insert_cols}) SELECT {select_exprs} FROM helpdesktimesheet")
    logger.info("Migrated HelpdeskTimesheet rows into the unified Timesheet")


async def retype_rate_per_hour_to_monetary(env):
    """`complex` hook for HelpdeskTicket.rate_per_hour: DOUBLE PRECISION -> NUMERIC.

    The field was declared `Float` and is a price — it becomes the unit price of the invoice
    line `action_create_invoice` raises — so it rendered as a bare number with no symbol and
    no currency rounding. `Monetary` stores NUMERIC, so the column has to follow.

    A widening cast: every double survives it, and the values are money already. Guarded on
    the CURRENT type so a fresh database (built as NUMERIC from the model) and a second run
    are both no-ops.
    """
    conn = env.conn

    current = await conn.fetchrow(
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_name = 'helpdeskticket' AND column_name = 'rate_per_hour'"
    )
    if not current or current["data_type"] != "double precision":
        return  # fresh DB (already NUMERIC), already migrated, or the column is not there

    from fullfinity.engine.migration_helpers import retype_column

    await retype_column(
        env,
        "HelpdeskTicket",
        "rate_per_hour",
        "NUMERIC",
        "rate_per_hour::numeric",
    )
    logger.info("Retyped HelpdeskTicket.rate_per_hour to NUMERIC for Monetary")
