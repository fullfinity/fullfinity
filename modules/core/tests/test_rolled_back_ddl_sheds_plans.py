# SPDX-License-Identifier: Apache-2.0
"""Guard: undoing a schema change sheds the plans it stranded, as making one does.

`TestCase.execute_ddl` drops asyncpg's cached prepared-statement plans when a test MOVES
the schema. Nothing did so when the test's savepoint moved it back — and that direction
strands plans just as hard.

A migration fixture puts back the pre-migration column, then writes a row through the ORM.
That INSERT's plan is prepared while the extra column exists, so its result row type
includes it. The rollback takes the column away without a word, and the next test to issue
the same statement text dies with `InvalidCachedStatementError` — in another file, on a
record it built correctly, and it passes in isolation.

It shipped exactly that way: a full-suite CI run failed in `integrations` on an
`Integration.create`, because `test_mode_carry_migration` (which adds each category's old
mode column, creates rows, and drops it again) happened to sort before it. Test files sort
in filesystem order, so the same commit passed on another machine.

The two methods below run in alphabetical order (`get_test_methods` sorts), which is the
whole point: the second one is the victim, and it only has a stale plan to trip over
because the first one ran.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k rolled_back_ddl
"""

from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase

# One statement text, issued by both tests — a plan is cached per text, so anything else
# would prepare a fresh one and prove nothing.
PROBE_QUERY = "SELECT * FROM uimenu WHERE id = $1"


class TestRolledBackDdlShedsPlans(TestCase):
    async def test_a_prepares_a_plan_while_an_extra_column_exists(self):
        """Not an assertion — the fixture half. Leaves a cached plan whose result type
        carries a column the next test's table will not have."""
        conn = env_ctx.get().conn
        await self.execute_ddl('ALTER TABLE uimenu ADD COLUMN "probe_col" jsonb')
        rows = await conn.fetch(PROBE_QUERY, 1)
        self.assertIn("probe_col", rows[0].keys() if rows else ["probe_col"])

    async def test_b_the_same_query_still_runs_once_that_test_rolled_back(self):
        """The victim. Without the shed this raises InvalidCachedStatementError, and
        because the run is inside a transaction asyncpg cannot re-prepare its way out."""
        conn = env_ctx.get().conn
        rows = await conn.fetch(PROBE_QUERY, 1)
        self.assertNotIn(
            "probe_col",
            list(rows[0].keys()) if rows else [],
            "the rolled-back column is gone, so the plan in use must be a fresh one",
        )
