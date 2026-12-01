# SPDX-License-Identifier: Apache-2.0
"""POS data migrations — hooks referenced by the module's schema-change ledger
(schema_changes.yaml). Each hook takes ``env`` and is written to be a no-op where it
doesn't apply (so it replays safely once per DB via the id clock)."""

import logging

logger = logging.getLogger(__name__)


async def move_terminal_reference_to_register(env):
    """Carry each till's card reader from the register↔tender link onto the register.

    The reader used to hang off the junction, one per (register, tender) pair. That is a
    finer grain than the hardware has — a till has ONE card reader — and it forced the
    register form to edit accepted tenders as a two-column grid, so that a field most
    installs leave blank could be typed into. The reader now lives on `PosRegister`, beside
    the printer, drawer, display and scale it sits next to physically.

    Runs BEFORE the old column is dropped (the ledger entry naming this hook is what drops
    it), so this is the only chance to keep the values.

    Where a register carries two DIFFERENT readers across two tenders, the first wins and
    the rest are logged. No till should have two, but silently picking one would hide a real
    configuration the merchant would otherwise rediscover at the terminal.
    """
    link = env.model_registry.get("FkPosRegisterTenderType")
    register = env.model_registry.get("PosRegister")
    if link is None or register is None:
        return  # pos not installed in this DB
    conn = env.conn

    from fullfinity.engine.db import quote_identifier

    link_table, register_table = link["_table_name"], register["_table_name"]
    exists = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns WHERE table_name = $1 AND column_name = $2",
        link_table, "terminal_reference",
    )
    if not exists:
        return  # already carried (or a fresh install that never had the column)

    rows = await conn.fetch(
        f"SELECT pos_register_id, terminal_reference FROM {quote_identifier(link_table)} "
        f"WHERE terminal_reference IS NOT NULL AND terminal_reference <> '' ORDER BY id"
    )
    chosen, dropped = {}, []
    for row in rows:
        register_id = row["pos_register_id"]
        reference = (row["terminal_reference"] or "").strip()
        if not reference:
            continue
        if register_id in chosen:
            if chosen[register_id] != reference:
                dropped.append((register_id, reference))
            continue
        chosen[register_id] = reference

    for register_id, reference in chosen.items():
        await conn.execute(
            f"UPDATE {quote_identifier(register_table)} SET terminal_reference = $1 WHERE id = $2",
            reference, register_id,
        )

    if chosen:
        logger.info("POS: carried %d card reader(s) onto their register", len(chosen))
    if dropped:
        logger.warning(
            "POS: %d further card reader(s) sat on registers that already had one and were "
            "not carried (a till has a single reader now): %s",
            len(dropped),
            ", ".join(f"register {rid} -> {ref}" for rid, ref in dropped),
        )
