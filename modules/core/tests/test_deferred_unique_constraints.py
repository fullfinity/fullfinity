# SPDX-License-Identifier: Apache-2.0
"""A new UNIQUE constraint is added AFTER the schema-change ledger replays, not during the
additive pass (MIGRATION_UPGRADE_DESIGN.md).

The additive pass runs first and the ledger replays after it. A constraint is a promise about
DATA, and on an existing database the rows that satisfy a new one are frequently produced by a
`data` ledger entry — `_unique_together = [("company", "number")]` on the financial documents
was only satisfiable once the entry clearing the "Draft" placeholder had run. Adding it in the
additive pass therefore aborted the whole upgrade on every database still holding the old
shape, and the entry that would have fixed it never got to run.

So `update_schema` stashes new constraints on `Env._pending_unique` and the orchestrator drains
them via `finalize_deferred_unique()` after replay. These tests pin both halves: generation
defers instead of emitting DDL, and the finalizer applies, skips or refuses with the rows named.
"""

from fullfinity.engine.db import DatabaseManager
from fullfinity.engine.env import Env
from fullfinity.engine.exceptions import InternalError
from fullfinity.engine.testing import TestCase


class DeferredUniqueGenerationTest(TestCase):
    """A new constraint must leave the additive query list and land in the deferred one."""

    def _definition(self, unique_together=None, number_unique=False):
        def field(kind, unique, **extra):
            spec = {"type": kind, "unique": unique, "store": True, "required": False}
            spec.update(extra)
            return spec

        return {
            "_table_name": "contact",
            "_unique_together": [tuple(t) for t in (unique_together or [])],
            "fields": {
                "name": field("Char", False),
                "number": field("Char", number_unique),
                "company": field("ManyToOne", False, related_model="Company", on_delete="CASCADE"),
            },
        }

    def _generate(self, source, target):
        return DatabaseManager()._generate_alter_table_queries(
            source, target, {"Contact": target}, None, model_name="Contact"
        )

    async def test_new_unique_together_is_deferred_not_emitted(self):
        source = self._definition()
        target = self._definition(unique_together=[("company", "number")])

        queries, _deferred_nn, _backfill, deferred_unique = self._generate(source, target)

        self.assertEqual(
            [(d["table"], d["constraint"], d["columns"]) for d in deferred_unique],
            [("contact", "contact_company_number_uniq", ["company_id", "number"])],
        )
        # And nothing in the additive stream still adds it — that is the whole point.
        self.assertNotIn("ADD CONSTRAINT", " ".join(queries).upper())

    async def test_new_single_column_unique_is_deferred(self):
        source = self._definition()
        target = self._definition(number_unique=True)

        queries, _deferred_nn, _backfill, deferred_unique = self._generate(source, target)

        self.assertEqual([d["columns"] for d in deferred_unique], [["number"]])
        self.assertNotIn("ADD CONSTRAINT", " ".join(queries).upper())

    async def test_dropping_a_constraint_stays_inline(self):
        """Only ADDING can fail on data. A drop always succeeds, so it must not be deferred —
        deferring it would leave the old constraint in force while the new shape is written."""
        source = self._definition(unique_together=[("company", "number")])
        target = self._definition()

        queries, _deferred_nn, _backfill, deferred_unique = self._generate(source, target)

        self.assertEqual(deferred_unique, [])
        self.assertIn("DROP CONSTRAINT", " ".join(queries).upper())


class FinalizeDeferredUniqueTest(TestCase):
    """The finalizer, against a real table."""

    async def setUp(self):
        await super().setUp()
        self.table = "test_deferred_unique"
        self.constraint = "test_deferred_unique_company_number_uniq"
        await self.execute_ddl(
            f"CREATE TABLE {self.table} (id SERIAL PRIMARY KEY, company_id INT, number TEXT)"
        )
        Env._pending_unique.pop(self.env.db_name, None)

    def _stash(self):
        Env._pending_unique.setdefault(self.env.db_name, []).append(
            {"table": self.table, "constraint": self.constraint, "columns": ["company_id", "number"]}
        )

    async def _constraint_exists(self):
        return bool(
            await self.env.conn.fetchval(
                "SELECT 1 FROM pg_constraint WHERE conname = $1", self.constraint
            )
        )

    async def test_applies_after_the_data_has_been_reshaped(self):
        """The real sequence: rows share the placeholder, a ledger `data` entry clears it, and
        only then is the constraint added — which is exactly why it could not go in earlier."""
        await self.env.conn.execute(
            f"INSERT INTO {self.table} (company_id, number) VALUES (1,'Draft'),(1,'Draft'),(1,'INV-1')"
        )
        self._stash()

        # Stand-in for the ledger entry that runs between the additive pass and this call.
        await self.env.conn.execute(f"UPDATE {self.table} SET number = NULL WHERE number = 'Draft'")

        await DatabaseManager().finalize_deferred_unique(self.env)

        self.assertTrue(await self._constraint_exists())
        # NULLs are distinct to a UNIQUE constraint — which is what lets any number of
        # unnumbered documents coexist under it.
        await self.env.conn.execute(f"INSERT INTO {self.table} (company_id, number) VALUES (1, NULL)")

    async def test_refuses_genuine_duplicates_and_names_them(self):
        await self.env.conn.execute(
            f"INSERT INTO {self.table} (company_id, number) VALUES (1,'INV-1'),(1,'INV-1')"
        )
        self._stash()

        with self.assertRaises(InternalError) as caught:
            await DatabaseManager().finalize_deferred_unique(self.env)

        message = str(caught.exception)
        self.assertIn(self.constraint, message)
        self.assertIn("INV-1", message)          # the offending value, which the driver error omits
        self.assertIn("2 rows", message)
        self.assertFalse(await self._constraint_exists())

    async def test_is_idempotent_and_a_noop_when_nothing_deferred(self):
        self._stash()
        await DatabaseManager().finalize_deferred_unique(self.env)
        self.assertTrue(await self._constraint_exists())

        # Draining is what makes a second pass free; re-stashing must not raise on the
        # constraint that is already there (a re-run of the same upgrade).
        self._stash()
        await DatabaseManager().finalize_deferred_unique(self.env)
        await DatabaseManager().finalize_deferred_unique(self.env)
        self.assertTrue(await self._constraint_exists())


class ComplexCarrierMessageTest(TestCase):
    """The additive pass refuses to retype a column or re-target a foreign key, and says so.
    What it says must depend on whether a `complex` ledger entry actually carries the change.

    For shipped code one always IS recorded (`check --only schema` fails the build otherwise),
    so the old wording — "record a complex migration via resolve" — was advice to go and do
    something already done, printed at WARNING on every upgrade. Nothing catches a misleading
    message, hence this test.
    """

    def _definition(self, rate_type="Char", gift_card_target="Coupon"):
        return {
            "_table_name": "widget",
            "_unique_together": [],
            "fields": {
                "rate": {"type": rate_type, "unique": False, "store": True, "required": False},
                "gift_card": {
                    "type": "ManyToOne",
                    "unique": False,
                    "store": True,
                    "required": False,
                    "related_model": gift_card_target,
                    "on_delete": "SET NULL",
                },
            },
        }

    def _generate(self, covered, logs):
        from unittest.mock import patch

        source = self._definition()
        # Char -> Integer: a real retype (Float -> Monetary is a widening the pass applies in place).
        target = self._definition(rate_type="Integer", gift_card_target="GiftCard")
        with patch("fullfinity.engine.logging.logger.warning", lambda m, *a: logs.append(("warning", m))), \
             patch("fullfinity.engine.logging.logger.info", lambda m, *a: logs.append(("info", m))):
            DatabaseManager()._generate_alter_table_queries(
                source, target, {"Widget": target}, None,
                model_name="Widget", complex_covered=covered,
            )

    async def test_a_recorded_entry_is_reported_as_carried_not_as_a_todo(self):
        logs = []
        self._generate({("Widget", "rate"): 7, ("Widget", "gift_card"): 8}, logs)

        levels = {level for level, _ in logs}
        assert "warning" not in levels, f"nothing to warn about, yet: {logs}"
        joined = " ".join(message for _, message in logs)
        self.assertIn("ledger entry 7", joined)
        self.assertIn("ledger entry 8", joined)
        self.assertNotIn("resolve", joined)

    async def test_an_unrecorded_change_still_warns_and_says_what_to_do(self):
        logs = []
        self._generate({}, logs)

        warnings = " ".join(message for level, message in logs if level == "warning")
        self.assertIn("NO complex ledger entry is recorded", warnings)
        self.assertIn("resolve", warnings)
        self.assertIn("rate", warnings)
        self.assertIn("gift_card", warnings)
