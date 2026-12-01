# SPDX-License-Identifier: Apache-2.0
"""The review submission route, and the verified-purchase badge it stamps.

The bug this pins: the route walked the customer's orders in Python
(``order.lines`` → ``line.product_variant`` → ``variant.product``) with only
``lines`` prefetched, so the very first order line raised RelationshipError and
posting a review 500'd. It never surfaced in the suite because every review test
went at the model, not the route.

The badge is now one query, so these tests assert the ANSWER (bought / didn't
buy), which stays true however it is resolved.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx


class _StubRequest:
    """Just what the route reads: a JSON body, query params and headers."""

    def __init__(self, payload):
        self._payload = payload
        self.query_params = {}
        self.headers = {}

    async def json(self):
        return self._payload


class TestReviewSubmit(TestCase):
    """POST /shop/api/reviews — authorship, moderation state, verified purchase."""

    async def setUp(self):
        Product = get_model("Product")

        self.user = await self.ensure_admin_user()
        await self.user.fetch_related("contact")
        self.contact = self.user.contact
        self.act_as(self.user)

        # Listed in the shop: only a product the catalogue shows can be reviewed.
        self.bought = (
            await Product.create(name="Reviewed Bought Product", website_published=True)
        )[0]
        self.not_bought = (
            await Product.create(name="Reviewed Unbought Product", website_published=True)
        )[0]

    async def _controller(self):
        """The composed ``web`` controller, as a request gets it.

        The route body calls helpers contributed by the website module
        (``_signed_in_contact``, ``_get_website_for_request``), which the bare
        ``__inherit__ = "web"`` class doesn't carry on its own — building it raw
        would pass the test against a controller no request ever sees.

        Composed under a throwaway key so this doesn't mutate the cached entry the
        rest of the process shares (same approach as the portal render smoke test).
        Installed modules come from the Module TABLE: ``get_installed_modules()``
        reads an in-process cache that is unpopulated for an ephemeral test database.
        """
        from fullfinity.engine import controller as controller_mod
        from fullfinity.engine.controller import compose_controllers_for_db

        records = await get_model("Module").filter(state="Installed").all()
        installed = {m.identifier for m in records}

        env = env_ctx.get()
        probe = f"{env.db_name}__review_submit_probe"
        try:
            composed = compose_controllers_for_db(probe, installed).get("web")
        finally:
            controller_mod._db_controller_registries.pop(probe, None)
            controller_mod._db_route_registries.pop(probe, None)

        self.assertIsNotNone(composed, "no composed 'web' controller for this database")
        return composed()

    async def _confirmed_order_for(self, product):
        """A Confirmed order of ``self.contact`` carrying a line for *product*."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        ProductVariant = get_model("ProductVariant")

        variant = await ProductVariant.filter(product=product.id).first()
        self.assertIsNotNone(variant, "product has no variant to sell")

        order = await SaleOrder.create(contact=self.contact.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test line",
            product_variant=variant.id,
            quantity=1,
        )
        await order.update(state="Confirmed")
        return order

    async def _submit(self, product, **overrides):
        payload = {
            "product_id": product.id,
            "rating": 5,
            "title": "Good",
            "body": "Does what it says.",
        }
        payload.update(overrides)
        controller = await self._controller()
        return await controller.review_submit(_StubRequest(payload))

    async def _last_review_for(self, product):
        ProductReview = get_model("ProductReview")
        return await ProductReview.filter(product=product.id).order_by("id DESC").first()

    async def test_submitting_a_review_succeeds(self):
        """The route completes — it used to raise RelationshipError off the first order line."""
        await self._confirmed_order_for(self.bought)

        response = await self._submit(self.bought)
        self.assertEqual(response.status_code, 200)

        review = await self._last_review_for(self.bought)
        self.assertIsNotNone(review)
        self.assertEqual(review.rating, 5)
        self.assertEqual(review.contact, self.contact.id)

    async def test_buyer_is_marked_a_verified_purchase(self):
        await self._confirmed_order_for(self.bought)

        await self._submit(self.bought)

        review = await self._last_review_for(self.bought)
        self.assertTrue(
            review.verified_purchase,
            "a confirmed order carrying this product did not earn the badge",
        )

    async def test_non_buyer_is_not_marked_verified(self):
        """The badge must not be handed out for a product the reviewer never ordered."""
        await self._confirmed_order_for(self.bought)

        await self._submit(self.not_bought)

        review = await self._last_review_for(self.not_bought)
        self.assertFalse(
            review.verified_purchase,
            "a review of an unordered product was badged as a verified purchase",
        )

    async def test_draft_order_does_not_verify(self):
        """Only a Confirmed/Done order counts — a quotation is not a purchase."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        ProductVariant = get_model("ProductVariant")

        variant = await ProductVariant.filter(product=self.not_bought.id).first()
        order = await SaleOrder.create(contact=self.contact.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test line",
            product_variant=variant.id,
            quantity=1,
        )

        await self._submit(self.not_bought)

        review = await self._last_review_for(self.not_bought)
        self.assertFalse(review.verified_purchase)

    async def test_rating_outside_one_to_five_is_refused(self):
        response = await self._submit(self.bought, rating=6)
        self.assertEqual(response.status_code, 400)
