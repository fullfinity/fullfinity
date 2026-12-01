# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Subscriptions data migrations — hooks referenced by `data` ledger entries."""


async def staff_no_longer_read_subscriptions(env):
    """`data` id=1: every staff user used to be given the Subscriptions user role (the
    ordinary staff group implied it), so every employee could open the company's recurring
    revenue. The role is now assigned like any other app's. Removing the link from the data
    file stops a new install making it; this removes the one an existing database made.
    Users who were given the role directly keep it. Runs once per database."""
    from fullfinity.engine.base import elevate, get_model

    Group = get_model("Group")
    with elevate():
        staff = await Group.filter(identifier="core_internal").first()
        role = await Group.filter(identifier="subscriptions_user").first()
        if staff and role:
            await staff.update(implied_groups=[["unlink", [role.id]]])


async def billing_period_to_supply_period(env):
    """`data` id=2: carry each subscription invoice's billing period into its supply period.

    Subscriptions used to stamp the period an invoice bills on fields of their own
    (`subscription_period_start` / `_end`). Invoicing now owns the supply period every
    invoice states — printed, and in the e-invoice — and a subscription's billing period is
    exactly that, so the copy is gone. Runs BEFORE the ledger entries that drop the old
    columns; an invoice that already states a supply period keeps it. Idempotent, and a
    no-op on a database whose columns are already gone.
    """
    from fullfinity.engine.db import quote_identifier

    conn = env.conn
    table = env.model_registry["FinancialDocument"]["_table_name"]
    has_old = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = $1 AND column_name = 'subscription_period_start'",
        table,
    )
    if not has_old:
        return
    table_q = quote_identifier(table)
    await conn.execute(
        f"UPDATE {table_q} SET supply_date = subscription_period_start, "
        f"supply_end_date = subscription_period_end "
        f"WHERE subscription_period_start IS NOT NULL AND supply_date IS NULL"
    )
