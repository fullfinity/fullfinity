# SPDX-License-Identifier: Apache-2.0
"""A record-rule check must not settle the deferred-write buffer it is standing next to.

`update()` defers a single-record write — it buffers the values and returns without SQL, so
a loop editing many records flushes once at the end. `validate_access` then has to decide
whether the user may write those records, and with a record rule in force it asks the
database. That read auto-flushed, which is right for a user read and wrong here: the check
for record N+1 flushed the buffered write for record N, and every flush drained the cascade
queue and recomputed a whole page.

Measured on a 200-parent/1000-line corpus: 2 SQL statements became 1,197, and 14ms became
1.7 SECONDS — 130x. Bulk writes never showed it (they validate the whole set in one call),
so only a per-record loop under a rule was affected, which is what most document code is.

The fix is not "never flush": it is to flush only when a buffered write could change the
verdict — when the rule TESTS a field that has one pending. These tests pin both directions,
because getting the second one wrong is a security bug, not a slow test.

The rule used here deliberately tests a TEXT field with `ncontains`. An id-only or
permit-everything rule would be answered without touching the database at all (see
[[test_record_rule_in_memory_agrees_with_sql]] and [[test_record_rule_tautology_elision]]),
which would make these tests pass for the wrong reason.
"""

from fullfinity.engine.base import AccessError, get_model
from fullfinity.engine.models import elevate
from fullfinity.engine.testing import TestCase


class TestRecordRuleWriteReentrancy(TestCase):
    # `core_internal` is the base internal group — NOT "core_user", which does not exist.
    ROLE = "core_internal"
    MODEL = "ContactCategory"

    async def _grant_write(self):
        """Give the role write access to the fixture model.

        `core_internal` ships read-only on ContactCategory (only `core_admin` may write it),
        and admin is unusable here because it bypasses record rules outright — which is the
        very thing under test. So the grant is staged explicitly rather than borrowing
        whichever core model happens to be writable today.
        """
        group = await get_model("Group").filter(identifier=self.ROLE).first()
        registry_row = await get_model("ModelRegistry").filter(name=self.MODEL).first()
        await get_model("ModelAccess").create(
            name=f"Test {self.MODEL} write",
            model=registry_row,
            group=group,
            read_perm=True,
            write_perm=True,
            create_perm=True,
            delete_perm=True,
        )

    async def _rule_on(self, expression):
        group = await get_model("Group").filter(identifier=self.ROLE).first()
        rule = await get_model("RecordRule").create(
            name=f"Test rule on {self.MODEL}",
            model=self.MODEL,
            rule=expression,
            read_perm=True,
            write_perm=True,
            create_perm=True,
            delete_perm=True,
            groups=[["link", [group.id]]],
        )
        await self.env.build_caches(only_user_registry=True)
        return rule

    async def _fixture(self, expression):
        with elevate():
            await self._grant_write()
            await self._rule_on(expression)
            record = await get_model(self.MODEL).create(name="Reentrancy Probe")
        return record[0] if hasattr(record, "__getitem__") else record

    async def _persisted_color(self, record_id):
        """Read the column straight from Postgres.

        `is_model_dirty` cannot answer this question: the second update re-marks the model
        dirty right after the check, so it reads True whether or not a flush happened in
        between. What actually distinguishes the two is whether the FIRST write reached the
        database — so ask the database, on a raw connection that cannot trigger a flush of
        its own.
        """
        return await self.env.conn.fetchval(
            "SELECT color FROM contactcategory WHERE id = $1", record_id
        )

    async def _persisted_name(self, record_id):
        return await self.env.conn.fetchval(
            "SELECT name FROM contactcategory WHERE id = $1", record_id
        )

    async def test_check_does_not_flush_an_unrelated_pending_write(self):
        """A rule on `name` is untouched by a buffered write to `color` — so no flush."""
        record = await self._fixture("Q(name__ncontains='Forbidden')")
        async with self.act_as_role(self.ROLE):
            await record.update(color="#FDE388")
            self.assertTrue(
                self.env.is_model_dirty(self.MODEL),
                "the write was not deferred — this test cannot observe what it is for",
            )
            # The second update runs the rule check while the first is still buffered.
            await record.update(color="#C5E3ED")
            self.assertEqual(
                await self._persisted_color(record.id), None,
                "the record-rule check flushed a pending write it had no reason to settle "
                "— the first colour reached the database while the rule only tests `name`",
            )

    async def test_check_still_flushes_when_the_rule_tests_the_written_field(self):
        """The correctness half: a rule on `name` MUST see a buffered write to `name`.

        Skipping the flush here would judge the rule against stale database state and could
        authorise a write the rule forbids — so this is the direction that must never be
        optimised away.
        """
        record = await self._fixture("Q(name__ncontains='Forbidden')")
        async with self.act_as_role(self.ROLE):
            await record.update(name="Still Allowed")
            self.assertEqual(
                await self._persisted_name(record.id), "Reentrancy Probe",
                "the write was not deferred — this test cannot observe what it is for",
            )
            # The check for THIS write must settle the buffered one first, because the
            # rule is judged on `name` and `name` is exactly what is pending.
            await record.update(name="Also Allowed")
            self.assertEqual(
                await self._persisted_name(record.id), "Still Allowed",
                "a rule testing `name` did not settle the pending write to `name` — it was "
                "judged against stale database state",
            )

    async def test_pending_write_fields_reports_the_buffer(self):
        """The primitive the decision rests on."""
        record = await self._fixture("Q(name__ncontains='Forbidden')")
        async with self.act_as_role(self.ROLE):
            await record.update(color="#AEEEEE")
            pending = self.env.pending_write_fields(self.MODEL)
            self.assertIn("color", pending)
            self.assertNotIn("id", pending)

    async def test_an_id_only_rule_is_answered_in_memory_and_still_refuses(self):
        """`Q(id__lt=0)` excludes every persisted row, and is decided without a query.

        The in-memory shortcut must be a real check, not a fast yes.
        """
        record = await self._fixture("Q(id__lt=0)")
        async with self.act_as_role(self.ROLE):
            with self.assertRaises(AccessError):
                await record.update(color="#FFCBD3")
