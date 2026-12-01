# SPDX-License-Identifier: Apache-2.0
"""Data migrations referenced by this module's schema-change ledger (schema_changes.yaml).
Each hook takes ``env`` and is a no-op where it doesn't apply, so it replays safely."""


async def carry_meet_link_to_video_call(env):
    """Carry the old "Create Google Meet Link" switch onto the meeting's Video Call switch.

    Each calendar integration used to add its own switch to the meeting. A meeting now has
    one Video Call switch, and the company's video provider decides who makes the link.
    Runs BEFORE the old column is dropped (the ledger entry naming this hook drops it).
    """
    meeting = env.model_registry.get("Meeting")
    if meeting is None:
        return
    from fullfinity.engine.db import quote_identifier

    table = meeting["_table_name"]
    has_column = await env.conn.fetchrow(
        "SELECT 1 FROM information_schema.columns WHERE table_name = $1 AND column_name = $2",
        table, "google_meet_link",
    )
    if not has_column:
        return  # already carried, or a database that never had the switch
    await env.conn.execute(
        f"UPDATE {quote_identifier(table)} SET video_call = TRUE WHERE google_meet_link IS TRUE"
    )
