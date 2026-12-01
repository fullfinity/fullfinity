# SPDX-License-Identifier: Apache-2.0
"""LIMIT and OFFSET must actually reach the query.

Nothing asserted pagination. Blanking the LIMIT clause outright, and then the OFFSET
clause, left the whole suite green across crm, sales and invoicing — so a regression in
either would have shipped in silence, and the symptoms are not subtle: a list view that
loads the entire table, or page 2 quietly showing page 1 again.

The queryset is engine code, so this lives in core and uses `Contact` — a plain model with
no lifecycle of its own to interfere.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k pagination
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestPagination(TestCase):
    PREFIX = "Pagination Probe "

    async def setUp(self):
        Contact = get_model("Contact")
        self.names = [f"{self.PREFIX}{i:02d}" for i in range(6)]
        for name in self.names:
            await Contact.create(name=name, is_customer=True)

    def _page(self, records):
        return [r.name for r in records]

    async def _query(self):
        Contact = get_model("Contact")
        return Contact.filter(name__startswith=self.PREFIX).order_by("name ASC")

    async def test_limit_returns_exactly_that_many(self):
        rows = await (await self._query()).limit(2).all()
        self.assertEqual(
            len(rows), 2,
            f"limit(2) returned {len(rows)} rows — the LIMIT clause is not reaching the query",
        )

    async def test_offset_skips_the_leading_rows(self):
        rows = await (await self._query()).offset(2).all()
        self.assertEqual(
            self._page(rows), self.names[2:],
            "offset(2) did not skip the first two rows",
        )

    async def test_page_two_is_not_page_one(self):
        """The user-visible shape of a broken OFFSET: paging forward shows the same rows."""
        first_page = self._page(await (await self._query()).limit(2).offset(0).all())
        second_page = self._page(await (await self._query()).limit(2).offset(2).all())

        self.assertEqual(first_page, self.names[0:2])
        self.assertEqual(second_page, self.names[2:4])
        self.assertNotEqual(
            first_page, second_page,
            "page two returned the same rows as page one — paging is not advancing",
        )

    async def test_pages_tile_the_result_without_gaps_or_repeats(self):
        """Walking the pages must reconstruct the whole ordered set exactly once."""
        walked = []
        for offset in range(0, 6, 2):
            walked.extend(self._page(await (await self._query()).limit(2).offset(offset).all()))
        self.assertEqual(
            walked, self.names,
            "paging through the result did not reproduce it exactly — rows were dropped, "
            "repeated, or reordered",
        )

    async def test_first_respects_the_ordering(self):
        """`first()` sets its own limit of 1, so a broken LIMIT does not show up here — but
        returning the wrong END of the result would. Pinned in both directions."""
        ascending = await (await self._query()).first()
        Contact = get_model("Contact")
        descending = await Contact.filter(name__startswith=self.PREFIX).order_by(
            "name DESC"
        ).first()

        self.assertEqual(ascending.name, self.names[0])
        self.assertEqual(descending.name, self.names[-1])
