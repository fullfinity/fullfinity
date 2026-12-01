# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `recount_review_helpful_votes` data ledger entry.

`ProductReview.helpful_count` used to be a bare counter the public endpoint incremented,
once per click, recording nothing about who clicked — so a single visitor could run a
review up as far as they liked. It is now derived from `ProductReviewVote` rows, which
means the values stored before that have nothing behind them.

This proves the hook re-derives the count from the votes that exist (zeroing a fabricated
total), leaves an already-correct row alone, and can be run twice.

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce -k HelpfulVoteRecount
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.ecommerce.migrations import recount_review_helpful_votes


class TestHelpfulVoteRecount(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductReview = get_model("ProductReview")

        self.product = (await Product.create(name="Recount Probe Product"))[0]
        self.review = (
            await ProductReview.create(
                product=self.product.id,
                author_name="Shopper",
                rating=5,
                body="Worth it.",
                state="Published",
            )
        )[0]

    async def _stored_count(self):
        ProductReview = get_model("ProductReview")
        return await self.env.conn.fetchval(
            f"SELECT helpful_count FROM {ProductReview._table_name} WHERE id = $1",
            self.review.id,
        )

    async def _forge_legacy_count(self, value):
        """Put the row back the way the incrementing endpoint left it — straight to the
        column, because the field is calculated now and the ORM would re-derive it."""
        ProductReview = get_model("ProductReview")
        await self.env.conn.execute(
            f"UPDATE {ProductReview._table_name} SET helpful_count = $1 WHERE id = $2",
            value,
            self.review.id,
        )

    async def test_an_unbacked_count_is_zeroed(self):
        await self._forge_legacy_count(7)

        await recount_review_helpful_votes(self.env)

        self.assertEqual(
            await self._stored_count(),
            0,
            "a count with no votes behind it survived the recount",
        )

    async def test_a_count_is_re_derived_from_the_votes_that_exist(self):
        ProductReviewVote = get_model("ProductReviewVote")
        await ProductReviewVote.create(review=self.review.id, session_id="guest-a")
        await ProductReviewVote.create(review=self.review.id, session_id="guest-b")
        await self._forge_legacy_count(99)

        await recount_review_helpful_votes(self.env)

        self.assertEqual(await self._stored_count(), 2)

    async def test_running_it_twice_changes_nothing_further(self):
        ProductReviewVote = get_model("ProductReviewVote")
        await ProductReviewVote.create(review=self.review.id, session_id="guest-a")

        await recount_review_helpful_votes(self.env)
        await recount_review_helpful_votes(self.env)

        self.assertEqual(await self._stored_count(), 1)
