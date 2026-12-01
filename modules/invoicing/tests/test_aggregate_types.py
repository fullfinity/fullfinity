# SPDX-License-Identifier: Apache-2.0
"""An aggregate answers with the same TYPE whichever way it is asked.

Postgres sums a numeric column to `Decimal`. `QuerySet.sum()`/`avg()` have long coerced that
to float, because a value whose type depends on the column it came from breaks one arithmetic
expression later — and it breaks where the numbers are COMBINED, not where they were fetched,
so it reads as a bug in the maths.

`annotate(Sum(...))` did not coerce, so the two aggregate paths disagreed. It shipped as a
journal's overview chart dying on `float + Decimal` while building a running total — and only
on a database with entries in the last seven days, since an empty group set never reaches the
addition.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k aggregate_types
"""

from decimal import Decimal

from fullfinity.engine.base import Q, Sum, Count, get_model
from fullfinity.engine.testing import TestCase


class AggregateTypeTests(TestCase):
    async def _lines(self):
        """Journal entry lines are the shape that broke: Monetary columns, grouped by date."""
        return get_model("JournalEntryLine")

    async def test_annotate_sum_matches_plain_sum(self):
        """The contract: the same question, asked two ways, answers with one type."""
        JournalEntryLine = await self._lines()
        rows = (
            await JournalEntryLine.filter()
            .order_by()
            .annotate(debit_total=Sum("debit"))
            .group_by("entry__date")
            .all()
        )
        if not rows:
            self.skipTest("no journal entry lines in this database")
        for row in rows:
            value = row.get("debit_total")
            if value is not None:
                self.assertFalse(isinstance(value, Decimal), "annotate handed back a raw Decimal")

    async def test_an_annotated_total_can_be_added_to_a_plain_sum(self):
        """The failing expression itself — a running total accumulating grouped deltas onto an
        opening balance. This raised TypeError before the coercion."""
        JournalEntryLine = await self._lines()
        opening = (await JournalEntryLine.filter().sum("debit")) or 0
        rows = (
            await JournalEntryLine.filter()
            .order_by()
            .annotate(debit_total=Sum("debit"))
            .group_by("entry__date")
            .all()
        )
        if not rows:
            self.skipTest("no journal entry lines in this database")
        for row in rows:
            opening += row.get("debit_total") or 0      # must not raise
        self.assertIsNotNone(opening)

    async def test_a_count_stays_an_integer(self):
        """Counts are not money. Coercing them to float would be its own surprise."""
        JournalEntryLine = await self._lines()
        rows = (
            await JournalEntryLine.filter()
            .order_by()
            .annotate(n=Count("id"))
            .group_by("entry__date")
            .all()
        )
        if not rows:
            self.skipTest("no journal entry lines in this database")
        self.assertIsInstance(rows[0]["n"], int)

    async def test_the_journal_overview_chart_builds(self):
        """The surface that actually crashed: a journal's non-stored overview chart, which any
        read of a Journal hydrates — so this broke the journal list, not just the dashboard."""
        journals = await get_model("Journal").filter().all()
        if not journals:
            self.skipTest("no journals in this database")
        for journal in journals:
            self.assertIsNotNone(journal.overview_chart_data)
