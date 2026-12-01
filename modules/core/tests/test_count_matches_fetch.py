# SPDX-License-Identifier: Apache-2.0
"""`count()` must answer for the same rows `all()` returns.

A filter that reaches through a to-many relation is compiled as a JOIN, and a record whose
related side matches the condition more than once appears in the joined result more than once.
`all()` collapses that back to records; `COUNT(*)` counted the join rows. So the two disagreed
about the SAME query object — silently, and only for the multi-value case, which is why it
survived: filtering on one value is right, filtering on two is not.

Everything that paginates reads that number. A storefront filtered to two colours reported "2
products" over a single card; a page count derived the same way promises pages that do not
exist.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k CountMatchesFetch
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestCountMatchesFetch(TestCase):
    async def setUp(self):
        Group = get_model("Group")
        self.User = get_model("User")

        self.alpha = (await Group.create(name="Count Probe Alpha"))[0]
        self.beta = (await Group.create(name="Count Probe Beta"))[0]

        # ONE user in BOTH groups. That is the whole fixture: a single record whose related
        # side satisfies the condition twice. Internal rides along because every account must
        # answer the User Type category; the counts below are filtered to alpha/beta, so it
        # changes nothing they measure.
        internal = await Group.filter(identifier="core_internal").first()
        self.user = (
            await self.User.create(
                name="Count Probe User",
                email="count.probe@example.com",
                groups=[["link", [self.alpha.id, self.beta.id, internal.id]]],
            )
        )[0]

    def _query(self, group_ids):
        return self.User.filter(id=self.user.id).filter(groups__id__in=group_ids)

    async def test_one_matching_relation_row_agrees(self):
        """The case that already worked — pinned so a fix cannot regress it."""
        query = self._query([self.alpha.id])
        self.assertEqual(await query.count(), len(await self._query([self.alpha.id]).all()))

    async def test_two_matching_relation_rows_still_count_one_record(self):
        """The bug. One user, two matching groups: `all()` returns one record, and `count()`
        used to return two because it counted the rows of the join rather than the records."""
        rows = await self._query([self.alpha.id, self.beta.id]).all()
        counted = await self._query([self.alpha.id, self.beta.id]).count()

        self.assertEqual(len(rows), 1, "fixture is wrong: expected exactly one matching user")
        self.assertEqual(
            counted,
            1,
            "count() counted join rows rather than records — every pager built on it "
            "promises results that are not there",
        )

    async def test_a_plain_count_is_unaffected(self):
        """No relation in the filter means no join, and nothing about this should change."""
        direct = await self.User.filter(id=self.user.id).count()
        self.assertEqual(direct, 1)
