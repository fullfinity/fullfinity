# SPDX-License-Identifier: Apache-2.0
"""A read through a relation sees the JOINED model's buffered writes.

Writes are buffered and flushed lazily before reads. The read used to settle only the
model it queried, so a filter that traversed a relation read the joined table as it stood
before this transaction's pending writes — a wrong answer with no error. Confirming a
purchase agreement and then asking its lines for `agreement__state="Confirmed"` found
nothing. See `QuerySet._settle_pending_writes`.

Each test first asserts the write IS still buffered: if a future change flushed it eagerly,
the read would pass without exercising the join at all, and the test would prove nothing.
"""

import logging

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase


class TestFlushJoinedTables(TestCase):
    """Fields chosen because NOTHING computes from them.

    A write to a field another model's calculation depends on is flagged cascade-pending,
    and that flag already made every read settle it — so such a field passes with or
    without the fix. The defect lived only where nothing depends on the written field (an
    agreement's `state`); the preconditions below pin that the tests stay on that ground.
    """

    async def _fixture(self):
        Industry = get_model("Industry")
        Contact = get_model("Contact")
        industry = (await Industry.create(name="Probe Industry"))[0]
        contact = (await Contact.create(name="Probe Contact", industry=industry.id, website="https://a.example"))[0]
        # Settle the creates so only the write under test is pending.
        await Contact.flush()
        return industry, contact

    def _assert_only_buffered(self, model_name):
        env = env_ctx.get()
        self.assertTrue(
            env.is_model_dirty(model_name),
            f"precondition: the {model_name} write must still be buffered, or the read never "
            "exercises the joined-table flush",
        )
        self.assertNotIn(
            model_name, env.cascade_pending_models(),
            f"precondition: {model_name} must not be cascade-pending — that older path already "
            "settles it, and the test would pass with the defect present",
        )

    async def test_forward_join_filter_sees_pending_write(self):
        Contact = get_model("Contact")
        industry, contact = await self._fixture()

        await industry.update(active=False)
        self._assert_only_buffered("Industry")
        self.assertFalse(env_ctx.get().is_model_dirty("Contact"))

        found = await Contact.filter(Q(industry__active=False) & Q(id=contact.id)).all()
        self.assertEqual([c.id for c in found], [contact.id])

    async def test_count_and_exists_see_pending_write(self):
        Contact = get_model("Contact")
        industry, contact = await self._fixture()

        await industry.update(active=False)
        self._assert_only_buffered("Industry")
        self.assertEqual(
            await Contact.filter(Q(industry__active=False) & Q(id=contact.id)).count(), 1
        )

        await industry.update(active=True)
        self._assert_only_buffered("Industry")
        self.assertTrue(
            await Contact.filter(Q(industry__active=True) & Q(id=contact.id)).exists()
        )

    async def test_stale_value_no_longer_matches(self):
        """The old value must stop matching, not only the new one start."""
        Contact = get_model("Contact")
        industry, contact = await self._fixture()

        await industry.update(active=False)
        self._assert_only_buffered("Industry")
        self.assertEqual(
            await Contact.filter(Q(industry__active=True) & Q(id=contact.id)).count(), 0
        )

    async def test_collection_subquery_sees_pending_write(self):
        """A filter over a OneToMany goes through a subquery on the child table."""
        Industry = get_model("Industry")
        industry, contact = await self._fixture()

        # The stored form: `website` is a `url=True` field, so a bare host would be written
        # as https://… and this equality filter would be testing that, not the flush.
        await contact.update(website="https://b.example")
        self._assert_only_buffered("Contact")
        self.assertFalse(env_ctx.get().is_model_dirty("Industry"))

        found = await Industry.filter(
            Q(contacts__website="https://b.example") & Q(id=industry.id)
        ).include_archived().all()
        self.assertEqual([i.id for i in found], [industry.id])

    async def test_a_loop_of_forced_flushes_is_counted_and_reported(self):
        """The cost of the fix is measured, not assumed: each flush a joined read forces is
        counted per call site, and a site that does it 50 times in a transaction warns."""
        Contact = get_model("Contact")
        industry, contact = await self._fixture()
        env = env_ctx.get()
        env._join_flush_counts.clear()

        captured = []

        class _Capture(logging.Handler):
            def emit(self, record):
                captured.append(record.getMessage())

        handler = _Capture(level=logging.WARNING)
        logging.getLogger("fullfinity").addHandler(handler)
        try:
            for i in range(50):
                await industry.update(active=bool(i % 2))
                await Contact.filter(Q(industry__active=bool(i % 2)) & Q(id=contact.id)).count()
        finally:
            logging.getLogger("fullfinity").removeHandler(handler)

        counts = [n for (site, queried, flushed), n in env._join_flush_counts.items()
                  if queried == "Contact" and flushed == "Industry"]
        self.assertEqual(counts, [50], "one call site, one forced flush per pass")
        site = next(iter(env._join_flush_counts))[0]
        self.assertIn("test_flush_joined_tables.py", site, "the site names the app caller")
        self.assertTrue(any("forced 50 flushes of Industry" in line for line in captured))
