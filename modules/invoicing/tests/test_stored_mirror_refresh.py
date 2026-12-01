# SPDX-License-Identifier: Apache-2.0
"""Fixture for core ledger entry 54 — `refresh_stored_mirrors`.

A release refreshed a stored mirror on a parent's LAST child only, so a database traded on it
holds posted journal entries whose other lines still say "Draft" (`entry_state`) — and the
books check, open items and every report filtering on the mirror see half an entry. The
upgrade rehearsal (tests/upgrade_rehearsal.py) found 4,998 such lines after six simulated
months. The migration re-derives every stored mirror from its source where the source has a
value, and leaves a value the creating code supplied over an EMPTY path alone.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_stored_mirror_refresh
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.models import Model
from fullfinity.modules.core.migrations import _mirror_sql_plan, refresh_stored_mirrors
from fullfinity.modules.invoicing.tests.test_books_check import BooksCheckTestBase


class TestStoredMirrorRefresh(BooksCheckTestBase):
    async def _state_of(self, line_ids):
        rows = await self.env.conn.fetch(
            "SELECT id, entry_state FROM journalentryline WHERE id = ANY($1::bigint[]) ORDER BY id", line_ids)
        return [r["entry_state"] for r in rows]

    async def test_lines_left_behind_by_the_last_child_refresh_are_corrected(self):
        entry, lines = await self._entry((self.receivable, 100.0, 0.0), (self.income, 0.0, 60.0),
                                         (self.income, 0.0, 40.0))
        ids = [line.id for line in lines]
        await Model.flush()
        # What the old release left: the entry posted, only its last line told.
        await self.env.conn.execute(
            "UPDATE journalentryline SET entry_state = 'Draft' WHERE id = ANY($1::bigint[]) AND id <> $2",
            ids, max(ids))
        self.assertEqual(await self._state_of(ids), ["Draft", "Draft", "Posted"])
        found = await get_model("BooksCheck").run(self.company.id)
        self.assertTrue(any(item["check"] == "Journal entry balance" for item in found),
                        "the stale mirror makes the posted entry look unbalanced")

        corrected = await refresh_stored_mirrors(self.env)

        self.assertEqual(await self._state_of(ids), ["Posted", "Posted", "Posted"])
        self.assertGreaterEqual(corrected.get("JournalEntryLine.entry_state", 0), 2)
        self.assertEqual(await get_model("BooksCheck").run(self.company.id), [])

    async def test_a_database_whose_mirrors_agree_changes_nothing(self):
        await self._entry((self.receivable, 10.0, 0.0), (self.income, 0.0, 10.0))
        await Model.flush()
        await refresh_stored_mirrors(self.env)  # whatever the shared fixtures need, once
        self.assertEqual(await refresh_stored_mirrors(self.env), {})

    async def test_a_value_supplied_over_an_empty_path_is_kept(self):
        """The path ends empty (no source value): the mirror holds what the creating code
        supplied, and the migration leaves it — only a source WITH a value is copied."""
        entry, lines = await self._entry((self.receivable, 5.0, 0.0), (self.income, 0.0, 5.0))
        await Model.flush()
        # A line whose entry has no state to copy: its own value stands.
        await self.env.conn.execute("UPDATE journalentry SET state = NULL WHERE id = $1", entry.id)
        await self.env.conn.execute(
            "UPDATE journalentryline SET entry_state = 'Posted' WHERE entry_id = $1", entry.id)
        await refresh_stored_mirrors(self.env)
        self.assertEqual(await self._state_of([line.id for line in lines]), ["Posted", "Posted"])

    async def test_the_plan_covers_the_mirrors_the_books_read(self):
        plans, _unplanned = _mirror_sql_plan(self.env.model_cache)
        labels = {label for *_rest, label in plans}
        for label in ("JournalEntryLine.entry_state", "FinancialDocumentLine.doc_state",
                      "JournalEntryLine.company"):
            self.assertIn(label, labels)
