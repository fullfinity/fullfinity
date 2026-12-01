# SPDX-License-Identifier: Apache-2.0
"""Fleet data migrations — hooks referenced by `data` ledger entries (schema_changes.yaml)."""
import logging

logger = logging.getLogger(__name__)

SHIPPED = "fleet_activity_reminder"


async def adopt_reminder_activity_type(env):
    """Contract renewal reminders used to find their activity type by NAME
    (`get_or_create(name="Reminder")`), minting an identifier-less "Reminder" type on first
    use. The type now ships in data/ as `fleet_activity_reminder` and is resolved by that
    identifier — so on a database that already has the minted one, loading the shipped one
    would leave two "Reminder" types side by side.

    Ledger replay runs before data load, so the usual case is ADOPTION: stamp the shipped
    identifier on the minted type, and the apply_once data record then finds it and leaves
    it (and any rename the company made) alone. If the shipped type is already present (a
    database that loaded the new data first), the minted one is MERGED into it: its
    activities move across and it is deleted.
    """
    conn = env.conn
    minted = await conn.fetch(
        "SELECT id FROM activitytype WHERE name = 'Reminder' "
        "AND (identifier IS NULL OR identifier = '') ORDER BY id"
    )
    if not minted:
        return
    shipped_id = await conn.fetchval("SELECT id FROM activitytype WHERE identifier = $1", SHIPPED)
    stray_ids = [r["id"] for r in minted]
    if shipped_id is None:
        shipped_id = stray_ids.pop(0)
        await conn.execute("UPDATE activitytype SET identifier = $1 WHERE id = $2", SHIPPED, shipped_id)
    if stray_ids:
        # Every column that references an activity type (activities, plan steps, …) — read
        # from the catalog so a referrer added later is not silently left pointing at a row
        # about to be deleted.
        referrers = await conn.fetch(
            """
            SELECT cl.relname AS table_name, att.attname AS column_name
              FROM pg_constraint con
              JOIN pg_class cl ON cl.oid = con.conrelid
              JOIN pg_attribute att ON att.attrelid = con.conrelid AND att.attnum = ANY(con.conkey)
             WHERE con.contype = 'f' AND con.confrelid = 'activitytype'::regclass
            """
        )
        for ref in referrers:
            await conn.execute(
                f'UPDATE "{ref["table_name"]}" SET "{ref["column_name"]}" = $1 '
                f'WHERE "{ref["column_name"]}" = ANY($2::int[])',
                shipped_id, stray_ids,
            )
        await conn.execute("DELETE FROM activitytype WHERE id = ANY($1::int[])", stray_ids)
    logger.info("Fleet reminder activity type adopted as %s (%d duplicate(s) merged).", SHIPPED, len(stray_ids))
