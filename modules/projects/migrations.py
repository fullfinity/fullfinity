# SPDX-License-Identifier: Apache-2.0
"""Projects data migrations — hooks referenced by `data` ledger entries (schema_changes.yaml)."""
import logging

logger = logging.getLogger(__name__)


async def migrate_project_timesheets(env):
    """Copy legacy ProjectTimesheet rows into the unified Timesheet table.

    ProjectTimesheet (its own `projecttimesheet` table) was folded into the shared
    `Timesheet` model; projects now only *extends* Timesheet with task/project. This runs
    during replay BEFORE the paired `delete_model` drops `projecttimesheet`, so both
    tables still exist here.

    - `is_billable` lived on `projecttimesheet` only when `project_invoicing` was installed,
      and only exists on `timesheet` when `timesheet_invoicing` is — carried when both are.
    - Idempotent: a no-op once `projecttimesheet` is gone (fresh DBs, or a second run).
    """
    conn = env.conn

    exists = await conn.fetchrow(
        "SELECT 1 FROM information_schema.tables WHERE table_name = 'projecttimesheet'"
    )
    if not exists:
        return  # fresh DB, or already migrated + dropped

    src_billable = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'projecttimesheet' AND column_name = 'is_billable'"
    )
    dst_billable = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'timesheet' AND column_name = 'is_billable'"
    )
    carry_billable = bool(src_billable and dst_billable)

    insert_cols = "user_id, date, hours, description, task_id, project_id"
    select_exprs = insert_cols
    if carry_billable:
        insert_cols += ", is_billable"
        select_exprs += ", is_billable"
    # approval_state exists (NOT NULL) only when timesheet_approval is co-installed; the legacy
    # source has no such column. Fill it with 'Approved' so migrated time stays billable (it
    # was billable in the old model) instead of violating the not-null constraint.
    dst_approval = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'timesheet' AND column_name = 'approval_state'"
    )
    if dst_approval:
        insert_cols += ", approval_state"
        select_exprs += ", 'Approved'"
    await conn.execute(f"INSERT INTO timesheet ({insert_cols}) SELECT {select_exprs} FROM projecttimesheet")
    logger.info("Migrated ProjectTimesheet rows into the unified Timesheet")
