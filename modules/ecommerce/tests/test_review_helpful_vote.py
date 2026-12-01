# SPDX-License-Identifier: Apache-2.0
"""The "helpful" vote on a storefront review — once per shopper, not once per click.

The bug this pins: POST /shop/api/reviews/<id>/helpful incremented a counter and recorded
nothing about who clicked, so the same visitor could raise a review's score as far as they
cared to click — the button was only disabled in the page's own JS, which came back
enabled on the next reload. A review in a live shop reached "Helpful (3)" from one person.

The vote is now a record keyed on the voter (their account, or the shared guest session
cookie the cart and wishlist use), and `helpful_count` is derived from those rows. These
tests assert the ANSWER — the count after N clicks — which stays true however it is stored.

One branch is asserted at the model rather than through the route: the session cookie the
route mints for a visitor carrying neither an account nor a session. Every user the harness
can act as is signed in (a role user starts from the Default User Template's groups, so it
holds `core_internal`), and a signed-in shopper is keyed on their contact and never reaches
that branch. `test_a_vote_needs_an_identity` pins what the cookie is *for*.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class _StubRequest:
    """Just what the route reads: cookies, query params and headers."""

    def __init__(self, cookies=None):
        self.cookies = cookies or {}
        self.query_params = {}
        self.headers = {}


class TestReviewHelpfulVote(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductReview = get_model("ProductReview")

        self.user = await self.ensure_admin_user()
        await self.user.fetch_related("contact")
        self.contact = self.user.contact
        self.act_as(self.user)

        self.product = (await Product.create(name="Helpful Vote Probe"))[0]
        self.review = (
            await ProductReview.create(
                product=self.product.id,
                author_name="Shopper",
                rating=5,
                body="Does the job.",
                state="Published",
            )
        )[0]

    async def _controller(self):
        """The composed ``web`` controller, as a request gets it.

        The route calls ``_signed_in_contact()``, contributed by the website module, which
        a bare ``__inherit__ = "web"`` class doesn't carry — building it raw would pass the
        test against a controller no request ever sees. (Same approach as the review-submit
        and portal render tests.)
        """
        from fullfinity.engine import controller as controller_mod
        from fullfinity.engine.controller import compose_controllers_for_db

        records = await get_model("Module").filter(state="Installed").all()
        installed = {m.identifier for m in records}

        env = env_ctx.get()
        probe = f"{env.db_name}__helpful_vote_probe"
        try:
            composed = compose_controllers_for_db(probe, installed).get("web")
        finally:
            controller_mod._db_controller_registries.pop(probe, None)
            controller_mod._db_route_registries.pop(probe, None)

        self.assertIsNotNone(composed, "no composed 'web' controller for this database")
        return composed()

    async def _vote(self, cookies=None):
        controller = await self._controller()
        return await controller.review_helpful(_StubRequest(cookies), self.review.id)

    async def _count(self):
        ProductReview = get_model("ProductReview")
        review = await ProductReview.filter(id=self.review.id).first()
        return review.helpful_count or 0

    async def test_first_vote_counts(self):
        response = await self._vote()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(await self._count(), 1)

    async def test_clicking_again_does_not_raise_the_count(self):
        """The reported bug: one shopper, three clicks, "Helpful (3)"."""
        await self._vote()
        await self._vote()
        await self._vote()

        self.assertEqual(
            await self._count(),
            1,
            "the same shopper voted more than once",
        )

    async def test_a_second_shopper_does_count(self):
        """Idempotency must not turn into "only ever one vote"."""
        await self._vote()

        ProductReviewVote = get_model("ProductReviewVote")
        await ProductReviewVote.register(self.review.id, session_id="another-guest")

        self.assertEqual(await self._count(), 2)

    async def test_two_guests_are_told_apart_by_their_session(self):
        ProductReviewVote = get_model("ProductReviewVote")
        await ProductReviewVote.register(self.review.id, session_id="guest-a")
        await ProductReviewVote.register(self.review.id, session_id="guest-a")
        await ProductReviewVote.register(self.review.id, session_id="guest-b")

        self.assertEqual(await self._count(), 2)

    async def test_a_guest_vote_is_claimed_when_they_sign_in(self):
        """Voting as a guest and then again signed-in is one shopper, so one vote."""
        ProductReviewVote = get_model("ProductReviewVote")
        await ProductReviewVote.register(self.review.id, session_id="guest-a")

        vote, created = await ProductReviewVote.register(
            self.review.id, contact=self.contact, session_id="guest-a"
        )

        self.assertFalse(created, "the signed-in shopper cast a second vote")
        self.assertEqual(vote.contact_id, self.contact.id, "the guest vote was not claimed")
        self.assertEqual(await self._count(), 1)

    async def test_a_vote_needs_an_identity(self):
        """With neither an account nor a session there is nobody to attribute a vote to, so
        none is recorded — which is why the route mints a session cookie for a visitor
        carrying neither *before* it gets here, rather than counting an anonymous click."""
        ProductReviewVote = get_model("ProductReviewVote")

        vote, created = await ProductReviewVote.register(self.review.id)

        self.assertIsNone(vote)
        self.assertFalse(created)
        self.assertEqual(await self._count(), 0)

    async def test_an_unpublished_review_cannot_be_voted_on(self):
        ProductReview = get_model("ProductReview")
        pending = (
            await ProductReview.create(
                product=self.product.id,
                author_name="Shopper",
                rating=4,
                body="Awaiting moderation.",
                state="Pending",
            )
        )[0]

        controller = await self._controller()
        response = await controller.review_helpful(_StubRequest(), pending.id)
        self.assertEqual(response.status_code, 404)
