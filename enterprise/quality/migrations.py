# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Quality data migrations — hooks referenced by the module's schema-change ledger
(schema_changes.yaml). Each hook takes ``env``, is a no-op where it doesn't apply, and
replays once per DB via the id clock."""

import logging

from fullfinity.engine.db import camel_to_snake, quote_identifier

logger = logging.getLogger(__name__)

# (legacy column on quality_control_point, junction model, its column on the target side)
_SCOPE_MOVES = (
    ("product_id", "FkProductQualityControlPoint", "product_id"),
    ("product_category_id", "FkProductCategoryQualityControlPoint", "product_category_id"),
)


async def carry_scope_to_multiselect(env):
    """A control point scoped to exactly one Product and one Product Category, which read as
    two filters that had to agree. They became multi-select lists (one question — which goods
    — answered by either list), so carry each existing single pick into its list and drop the
    legacy column.

    Idempotent: dropping the legacy column at the end makes a second pass a no-op, and a DB
    that never had it (fresh install) skips outright.
    """
    definition = env.model_registry.get("QualityControlPoint")
    if definition is None:
        return  # quality not installed in this DB
    table = definition["_table_name"]
    conn = env.conn

    if not await _table_exists(conn, table):
        return

    for legacy_column, junction_model, target_column in _SCOPE_MOVES:
        if not await _column_exists(conn, table, legacy_column):
            continue
        junction = env.model_registry.get(junction_model)
        junction_table = (
            junction["_table_name"] if junction else camel_to_snake(junction_model)
        )
        if not await _table_exists(conn, junction_table):
            continue

        moved = await conn.execute(
            f"INSERT INTO {quote_identifier(junction_table)} "
            f"(quality_control_point_id, {quote_identifier(target_column)}) "
            f"SELECT id, {quote_identifier(legacy_column)} FROM {quote_identifier(table)} "
            f"WHERE {quote_identifier(legacy_column)} IS NOT NULL "
            f"ON CONFLICT DO NOTHING"
        )
        await conn.execute(
            f"ALTER TABLE {quote_identifier(table)} "
            f"DROP COLUMN IF EXISTS {quote_identifier(legacy_column)}"
        )
        logger.info(
            "Quality control points: carried %s into %s (%s)",
            legacy_column, junction_table, moved,
        )


async def _table_exists(conn, table):
    row = await conn.fetchrow(
        "SELECT 1 FROM information_schema.tables WHERE table_name = $1", table
    )
    return bool(row)


async def _column_exists(conn, table, column):
    row = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = $1 AND column_name = $2",
        table,
        column,
    )
    return bool(row)


async def date_recorded_results(env):
    """Checks and alerts recorded before they carried the day of their result.

    `QualityCheck.checked_date` and `QualityAlert.solved_date` are stamped when a check turns
    Pass/Fail and an alert turns Solved, and the Overview counts its pass rate and solved
    alerts by them. A result recorded before the fields existed has neither, so it would fall
    outside every period. A decided check is frozen and a solved alert is terminal, so the
    last time the row was written is the day its result was recorded; that is the date given.

    Idempotent: only rows still without a date are touched.
    """
    for model, column, states in (
        ("QualityCheck", "checked_date", ("Pass", "Fail")),
        ("QualityAlert", "solved_date", ("Solved",)),
    ):
        definition = env.model_registry.get(model)
        if definition is None:
            return  # quality not installed in this DB
        table = definition["_table_name"]
        if not await _column_exists(env.conn, table, column):
            continue
        dated = await env.conn.execute(
            f"UPDATE {quote_identifier(table)} "
            f"SET {quote_identifier(column)} = COALESCE(updated_date, created_date)::date "
            f"WHERE {quote_identifier(column)} IS NULL AND state = ANY($1::text[]) "
            f"AND COALESCE(updated_date, created_date) IS NOT NULL",
            list(states),
        )
        logger.info("Quality: dated existing results on %s.%s (%s)", table, column, dated)


async def number_unnamed_references(env):
    """Checks and alerts saved as "New" instead of their QC-/QA- reference.

    Their reference is built from the id, and the name was computed before the row had one —
    so every check and alert created before the computes declared `id` reads "New" on its
    form, in lists and wherever it is linked (an alert's Source Check). Gives each the
    reference it would have been given.

    Idempotent: only rows still named "New" are touched.
    """
    for model, prefix in (("QualityCheck", "QC"), ("QualityAlert", "QA")):
        definition = env.model_registry.get(model)
        if definition is None:
            return  # quality not installed in this DB
        table = quote_identifier(definition["_table_name"])
        numbered = await env.conn.execute(
            f"UPDATE {table} SET name = $1 || '-' || lpad(id::text, 5, '0') WHERE name = 'New'",
            prefix,
        )
        logger.info("Quality: numbered unnamed references on %s (%s)", table, numbered)
