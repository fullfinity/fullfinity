# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `EmailBlock.category` complex ledger entry: the email-block palette was
consolidated from a per-block-type taxonomy (Text, Image, Button, …) into six reading-order
categories (Header, Hero, Content, Media, Call to Action, Footer), widening the Selection.

`recategorize_email_blocks` heals existing DBs whose `apply_once` seed rows still carry the
old categories. This proves the hook realigns a legacy row and is a no-op on a current one.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module campaign -k EmailBlockMigration
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.modules.campaign.migrations import recategorize_email_blocks


class TestEmailBlockMigration(TestCase):
    async def test_legacy_rows_are_recategorized(self):
        EmailBlock = get_model("EmailBlock")
        tbl = EmailBlock._table_name

        # Simulate a pre-consolidation DB: force two blocks back onto their old category +
        # name (as an apply_once upgrade would have left them).
        await self.env.conn.execute(
            f"UPDATE {tbl} SET category = 'Header', name = 'Header' WHERE identifier = 'email_block_header'"
        )
        await self.env.conn.execute(
            f"UPDATE {tbl} SET category = 'Button', name = 'Button' WHERE identifier = 'email_block_button'"
        )

        await recategorize_email_blocks(self.env)

        header = await EmailBlock.filter(identifier="email_block_header").first()
        self.assertEqual(header.category, "Header")
        self.assertEqual(header.name, "Logo")

        button = await EmailBlock.filter(identifier="email_block_button").first()
        self.assertEqual(button.category, "Call to Action")
        self.assertEqual(button.name, "Button")

    async def test_idempotent_on_current_rows(self):
        EmailBlock = get_model("EmailBlock")
        # Running against already-current rows changes nothing (values map to themselves).
        await recategorize_email_blocks(self.env)
        await recategorize_email_blocks(self.env)

        text = await EmailBlock.filter(identifier="email_block_text").first()
        self.assertEqual(text.category, "Content")
        # And every seeded category is one of the six canonical groups.
        blocks = await EmailBlock.filter().all()
        allowed = {"Header", "Hero", "Content", "Media", "Call to Action", "Footer"}
        for b in blocks:
            self.assertIn(b.category, allowed, f"{b.identifier} has stray category {b.category!r}")
