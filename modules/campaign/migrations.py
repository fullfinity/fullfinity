# SPDX-License-Identifier: Apache-2.0
"""Campaign data migrations — hooks referenced by the module's schema-change ledger
(schema_changes.yaml). Each hook takes ``env`` and is written to be a no-op where it
doesn't apply (so it replays safely once per DB via the id clock)."""

import logging

logger = logging.getLogger(__name__)

# The first email-block palette shipped eight blocks under a per-block-type taxonomy
# (Text, Image, Button, Divider, Spacer, …). The palette was consolidated into six
# reading-order categories (Header, Hero, Content, Media, Call to Action, Footer) so the
# add-block picker groups sensibly. `apply_once` seed records don't re-update on upgrade,
# so realign the eight originals by identifier to their canonical (category, name).
_CANONICAL_BLOCKS = {
    "email_block_header": ("Header", "Logo"),
    "email_block_hero": ("Hero", "Hero"),
    "email_block_text": ("Content", "Text"),
    "email_block_image": ("Media", "Image"),
    "email_block_button": ("Call to Action", "Button"),
    "email_block_divider": ("Content", "Divider"),
    "email_block_spacer": ("Content", "Spacer"),
    "email_block_footer": ("Footer", "Footer"),
}


async def recategorize_email_blocks(env):
    """Move the original eight seed blocks onto the consolidated six-category taxonomy.

    Idempotent: a fresh install already carries the new categories (this updates the same
    values back onto themselves), and a DB without the table (campaign not installed) skips.
    """
    definition = env.model_registry.get("EmailBlock")
    if definition is None:
        return  # campaign not installed in this DB
    table = definition["_table_name"]
    conn = env.conn

    exists = await conn.fetchrow(
        "SELECT 1 FROM information_schema.tables WHERE table_name = $1", table
    )
    if not exists:
        return

    from fullfinity.engine.db import quote_identifier

    tbl = quote_identifier(table)
    for identifier, (category, name) in _CANONICAL_BLOCKS.items():
        await conn.execute(
            f"UPDATE {tbl} SET category = $1, name = $2 WHERE identifier = $3",
            category, name, identifier,
        )
    logger.info("Recategorized %d legacy email blocks onto the six-category taxonomy", len(_CANONICAL_BLOCKS))
