# SPDX-License-Identifier: Apache-2.0
"""
Ecommerce Module Tests

Tests for ecommerce functionality including:
- Product slug generation and uniqueness
- Ecommerce category hierarchy, slug, product count, full_path
- Product review lifecycle (pending, publish, reject) and validation
- Shopping cart creation, merge, and abandoned cart recovery
- Wishlist creation for logged-in and anonymous users
- Multi-company isolation for carts and reviews
- Multi-currency cart behaviour via website shop settings
"""

from datetime import datetime, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.engine.context import env_ctx


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _get_or_create_company(name, identifier, currency):
    """Return an existing test company or create one."""
    Company = get_model("Company")
    company = await Company.filter(identifier=identifier).first()
    if not company:
        company = await Company.create(
            name=name,
            identifier=identifier,
            currency=currency,
        )
    return company


async def _ensure_currency(code, symbol="$", rounding=0.01):
    """Return an existing currency or create one."""
    Currency = get_model("Currency")
    cur = await Currency.filter(name=code).first()
    if not cur:
        cur = await Currency.create(name=code, symbol=symbol, rounding=rounding)
    return cur


async def _create_product(name, company=None, **extra):
    """Create a Product with minimal required fields."""
    Product = get_model("Product")
    vals = {"name": name}
    if company:
        vals["company"] = company
    vals.update(extra)
    product = await Product.create(**vals)
    return product[0]


async def _get_default_variant(product):
    """Return the first variant for *product*."""
    ProductVariant = get_model("ProductVariant")
    product_id = product.id
    variant = await ProductVariant.filter(product=product_id).first()
    return variant


async def _create_website(name, company, **extra):
    """Create a Website with required fields."""
    Website = get_model("Website")
    vals = {"name": name, "company": company}
    vals.update(extra)
    website = await Website.create(**vals)
    return website[0]


async def _create_contact(name, **extra):
    """Create a Contact."""
    Contact = get_model("Contact")
    vals = {"name": name}
    vals.update(extra)
    contact = await Contact.create(**vals)
    return contact[0]


async def _create_pricelist(name, currency, company=None):
    """Create a Pricelist."""
    Pricelist = get_model("Pricelist")
    vals = {"name": name, "currency": currency}
    if company:
        vals["company"] = company
    pl = await Pricelist.create(**vals)
    return pl


# ============================================================================
# Product Slug Generation
# ============================================================================


class TestProductSlugGeneration(TestCase):
    """Test automatic slug generation and uniqueness on Product."""

    async def test_slug_generated_from_name_on_create(self):
        """Creating a product auto-generates website_slug from its name."""
        Product = get_model("Product")

        product = await Product.create(name="Blue Widget Deluxe")
        self.assertIsNotNone(product.website_slug)
        self.assertEqual(product.website_slug, "blue-widget-deluxe")

    async def test_slug_uniqueness_appends_suffix(self):
        """When two products share a name the second gets a -2 suffix."""
        Product = get_model("Product")

        p1 = await Product.create(name="Unique Slug Test Item")
        p2 = await Product.create(name="Unique Slug Test Item")

        self.assertEqual(p1.website_slug, "unique-slug-test-item")
        self.assertEqual(p2.website_slug, "unique-slug-test-item-2")

    async def test_slug_not_overwritten_if_provided(self):
        """An explicitly provided slug is preserved on create."""
        Product = get_model("Product")

        product = await Product.create(
            name="Custom Slug Product",
            website_slug="my-custom-slug",
        )
        self.assertEqual(product.website_slug, "my-custom-slug")

    async def test_slug_updated_on_product_name_change(self):
        """Updating the product name regenerates the slug when none was set."""
        Product = get_model("Product")

        product = await Product.create(name="Original Slug Name")
        self.assertEqual(product.website_slug, "original-slug-name")

        # Clear slug so the update hook will regenerate it
        await product.update(website_slug=None)
        await product.update(name="Renamed Slug Name")

        # Re-fetch to see computed value
        refreshed = await Product.filter(id=product.id).first()
        self.assertEqual(refreshed.website_slug, "renamed-slug-name")


# ============================================================================
# Ecommerce Category
# ============================================================================


class TestEcommerceCategory(TestCase):
    """Test EcommerceCategory slug, hierarchy, full_path, and product_count."""

    async def test_category_slug_auto_generated(self):
        """Creating a category auto-generates slug from name."""
        EcommerceCategory = get_model("EcommerceCategory")

        cat = await EcommerceCategory.create(name="Men's Clothing")
        self.assertIsNotNone(cat.slug)
        self.assertEqual(cat.slug, "mens-clothing")

    async def test_category_full_path_computed(self):
        """full_path builds a recursive parent/child path."""
        EcommerceCategory = get_model("EcommerceCategory")

        parent = await EcommerceCategory.create(name="Apparel")
        child = await EcommerceCategory.create(name="T-Shirts", parent=parent)

        # Refetch to get stored computed field
        child = await EcommerceCategory.filter(id=child.id).first()
        self.assertEqual(child.full_path, "apparel/t-shirts")

    async def test_category_product_count_computed(self):
        """product_count reflects the number of M2M-linked products."""
        EcommerceCategory = get_model("EcommerceCategory")
        FkEcommerceCategoryProduct = get_model("FkEcommerceCategoryProduct")

        cat = await EcommerceCategory.create(name="Counted Category")

        p1 = await _create_product("Count Prod 1")
        p2 = await _create_product("Count Prod 2")

        await FkEcommerceCategoryProduct.create(ecommerce_category=cat, product=p1)
        await FkEcommerceCategoryProduct.create(ecommerce_category=cat, product=p2)

        # No compute to invoke: the field is an `aggregate=`, so reading the record IS the query.
        cat = await EcommerceCategory.filter(id=cat.id).first()
        self.assertEqual(cat.product_count, 2)

    async def test_category_hierarchy_parent_child(self):
        """child.parent correctly references the parent category."""
        EcommerceCategory = get_model("EcommerceCategory")

        parent = await EcommerceCategory.create(name="Electronics EC")
        child = await EcommerceCategory.create(name="Phones EC", parent=parent)

        child = await EcommerceCategory.filter(id=child.id).prefetch_related("parent").first()
        parent_id = child.parent.id
        self.assertEqual(parent_id, parent.id)


# ============================================================================
# Product Review
# ============================================================================


class TestProductReview(TestCase):
    """Test review lifecycle, validation, and computed rating stats."""

    async def setUp(self):
        self.product = await _create_product("Reviewed Product")

    async def _create_review(self, rating=5, body="Great product", state=None, **extra):
        ProductReview = get_model("ProductReview")
        vals = {
            "product": self.product,
            "author_name": "Tester",
            "rating": rating,
            "body": body,
        }
        vals.update(extra)
        review = await ProductReview.create(**vals)
        if state == "Published":
            await review.action_publish()
        elif state == "Rejected":
            await review.action_reject()
        return review

    async def test_a_shop_moderator_publishes_a_review(self):
        """As the e-commerce manager, not the administrator the rest runs as. Publishing
        recomputes the product's stored rating, and the engine used to demand edit rights
        on the PRODUCT for that derived write — refusing every moderator who could not
        edit products."""
        review = await self._create_review(rating=4)
        async with self.act_as_role("ecommerce_manager_group"):
            await review.action_publish()
            # Read back as the moderator — the recompute lands when the change is next read.
            product = await get_model("Product").filter(id=self.product.id).first()
        self.assertEqual(product.review_count, 1)
        self.assertAlmostEqual(product.avg_rating, 4.0)

    # --- state transitions ---

    async def test_review_starts_in_pending_state(self):
        """Newly created review defaults to Pending."""
        review = await self._create_review()
        self.assertEqual(review.state, "Pending")

    async def test_action_publish_transitions_to_published(self):
        """action_publish sets state to Published and records published_date."""
        review = await self._create_review()
        await review.action_publish()

        self.assertEqual(review.state, "Published")
        self.assertIsNotNone(review.published_date)

    async def test_action_reject_transitions_to_rejected(self):
        """action_reject sets state to Rejected."""
        review = await self._create_review()
        await review.action_reject()

        self.assertEqual(review.state, "Rejected")

    async def test_action_unpublish_returns_a_live_review_to_the_queue(self):
        """Unpublish takes a review off the store and back to Pending, not to Rejected —
        looking at it again is not the same decision as refusing it."""
        ProductReview = get_model("ProductReview")
        review = await self._create_review()
        await review.action_publish()

        await review.action_unpublish()

        # Read back rather than trusting the in-memory record: a write of None persists but
        # does not land back on the instance, so `review.published_date` still reads stale.
        refreshed = await ProductReview.filter(id=review.id).first()
        self.assertEqual(refreshed.state, "Pending")
        self.assertIsNone(
            refreshed.published_date,
            "a review that is not on the store still claims a published date",
        )

    async def test_rejected_review_can_be_published(self):
        """Moderation is revisitable: a review rejected in haste can still go up."""
        review = await self._create_review()
        await review.action_reject()

        await review.action_publish()

        self.assertEqual(review.state, "Published")
        self.assertIsNotNone(review.published_date)

    async def test_published_review_can_be_rejected(self):
        """...and one published in haste can be refused outright, taking it off the store."""
        ProductReview = get_model("ProductReview")
        review = await self._create_review()
        await review.action_publish()

        await review.action_reject()

        refreshed = await ProductReview.filter(id=review.id).first()
        self.assertEqual(refreshed.state, "Rejected")
        self.assertIsNone(refreshed.published_date)

    async def test_cannot_unpublish_a_review_that_is_not_published(self):
        review = await self._create_review()

        with self.assertRaises(UserError):
            await review.action_unpublish()

    async def test_repeating_a_decision_is_refused(self):
        """Each verb names a change; asking for one already in force is a mistake worth saying."""
        review = await self._create_review()
        await review.action_publish()
        with self.assertRaises(UserError):
            await review.action_publish()

        await review.action_reject()
        with self.assertRaises(UserError):
            await review.action_reject()

    # --- controlled edits ---
    #
    # Tests run under an ambient elevate(), which lifts the freeze — so every assertion
    # here runs as a real ecommerce manager, the role that actually moderates reviews.

    async def test_published_review_content_is_frozen(self):
        """A published review is the customer's words, live on the store. A moderator must
        not be able to rewrite the rating or the text of one while it is up."""
        ProductReview = get_model("ProductReview")
        review = await self._create_review(rating=2, body="Arrived broken.")
        await review.action_publish()
        live = await ProductReview.filter(id=review.id).first()

        async with self.act_as_role("ecommerce_manager_group"):
            with self.assertRaises(UserError):
                await ProductReview.update([live], rating=5)
            with self.assertRaises(UserError):
                await ProductReview.update([live], body="Arrived in perfect condition.")

    async def test_published_review_still_takes_a_shop_reply(self):
        """The freeze locks the customer's words, not the shop's answer to them."""
        ProductReview = get_model("ProductReview")
        review = await self._create_review()
        await review.action_publish()
        live = await ProductReview.filter(id=review.id).first()

        async with self.act_as_role("ecommerce_manager_group"):
            await ProductReview.update([live], admin_reply="Sorry about that — we've sent a replacement.")

        refreshed = await ProductReview.filter(id=review.id).first()
        self.assertEqual(refreshed.admin_reply, "Sorry about that — we've sent a replacement.")
        # The reply's date is stamped by writing the reply — it stayed blank before, which
        # left the review list's date filters matching nothing.
        self.assertIsNotNone(refreshed.admin_reply_date)

    async def test_clearing_the_reply_clears_its_date(self):
        ProductReview = get_model("ProductReview")
        review = await self._create_review()
        await ProductReview.update([review], admin_reply="Thanks!")
        review = await ProductReview.filter(id=review.id).first()
        self.assertIsNotNone(review.admin_reply_date)
        await ProductReview.update([review], admin_reply="")
        review = await ProductReview.filter(id=review.id).first()
        self.assertIsNone(review.admin_reply_date)

    def test_review_date_filters_use_the_submission_date(self):
        import os
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "views", "search_views.yaml")
        with open(path) as fh:
            text = fh.read()
        self.assertNotIn("Q(admin_reply_date__gte", text)

    async def test_unpublishing_thaws_the_review(self):
        """Taking it down is the path back to editing it — otherwise the freeze is a dead end."""
        ProductReview = get_model("ProductReview")
        review = await self._create_review(rating=2)
        await review.action_publish()
        await review.action_unpublish()
        thawed = await ProductReview.filter(id=review.id).first()

        async with self.act_as_role("ecommerce_manager_group"):
            await ProductReview.update([thawed], rating=3)

        refreshed = await ProductReview.filter(id=review.id).first()
        self.assertEqual(refreshed.rating, 3)

    async def test_pending_review_is_not_frozen(self):
        """The freeze is about being live on the store, not about being a review."""
        ProductReview = get_model("ProductReview")
        review = await self._create_review(rating=2)
        pending = await ProductReview.filter(id=review.id).first()

        async with self.act_as_role("ecommerce_manager_group"):
            await ProductReview.update([pending], rating=4)

        refreshed = await ProductReview.filter(id=review.id).first()
        self.assertEqual(refreshed.rating, 4)

    # --- validation ---

    async def test_rating_must_be_1_to_5(self):
        """Ratings outside 1-5 raise ValidationError."""
        ProductReview = get_model("ProductReview")

        with self.assertRaises(ValidationError):
            await ProductReview.create(
                product=self.product,
                author_name="Bad Rater",
                rating=0,
                body="Invalid",
            )

        with self.assertRaises(ValidationError):
            await ProductReview.create(
                product=self.product,
                author_name="Bad Rater",
                rating=6,
                body="Invalid",
            )

    # --- computed rating stats ---

    async def test_avg_rating_computed_from_published_reviews(self):
        """avg_rating is the mean of published review ratings only."""
        Product = get_model("Product")

        await self._create_review(rating=5, state="Published")
        await self._create_review(rating=3, state="Published")

        # No compute to invoke: the field is an `aggregate=`, so reading the record IS the query.
        product = await Product.filter(id=self.product.id).first()
        self.assertAlmostEqual(product.avg_rating, 4.0, places=1)

    async def test_pending_reviews_excluded_from_avg_rating(self):
        """Pending reviews do not affect avg_rating."""
        Product = get_model("Product")

        await self._create_review(rating=5, state="Published")
        await self._create_review(rating=1)  # stays Pending

        # No compute to invoke: the field is an `aggregate=`, so reading the record IS the query.
        product = await Product.filter(id=self.product.id).first()
        self.assertAlmostEqual(product.avg_rating, 5.0, places=1)

    async def test_review_count_reflects_published_only(self):
        """review_count only counts Published reviews."""
        Product = get_model("Product")

        await self._create_review(rating=4, state="Published")
        await self._create_review(rating=2, state="Published")
        await self._create_review(rating=3)  # Pending

        # No compute to invoke: the field is an `aggregate=`, so reading the record IS the query.
        product = await Product.filter(id=self.product.id).first()
        self.assertEqual(product.review_count, 2)


# ============================================================================
# Cart Management
# ============================================================================


class TestCartManagement(TestCase):
    """Test get_or_create_cart for logged-in users and guest sessions."""

    async def setUp(self):
        self.customer = await _create_contact(
            "Cart Test Customer",
            email="cart_test@example.com",
            entity_type="Person",
        )
        self.currency = await _ensure_currency("USD")
        self.company = await _get_or_create_company(
            "Cart Test Co",
            "cart_test_co",
            self.currency,
        )
        self.pricelist = await _create_pricelist(
            "Cart Test Pricelist",
            self.currency,
            company=self.company,
        )
        self.website = await _create_website(
            "Cart Test Site",
            company=self.company,
            shop_pricelist=self.pricelist,
        )

    async def test_get_or_create_cart_for_contact(self):
        """An existing Quote/Ecommerce cart is returned; otherwise a new one is created."""
        SaleOrder = get_model("SaleOrder")

        cart = await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)
        self.assertIsNotNone(cart)
        self.assertEqual(cart.origin, "Ecommerce")

        cart_id = cart.id

        # Calling again should return the same cart
        cart2 = await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)
        self.assertEqual(cart2.id, cart_id)

    async def test_get_or_create_cart_for_guest_session(self):
        """A guest session gets a cart backed by a placeholder contact."""
        SaleOrder = get_model("SaleOrder")

        cart = await SaleOrder.get_or_create_cart(session_id="guest-sess-001", website=self.website)
        self.assertIsNotNone(cart)
        self.assertEqual(cart.origin, "Ecommerce")

    async def test_single_active_cart_per_contact(self):
        """Repeated calls for the same contact return the same cart."""
        SaleOrder = get_model("SaleOrder")

        cart1 = await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)
        cart2 = await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)
        self.assertEqual(cart1.id, cart2.id)

    async def test_single_active_cart_per_session(self):
        """Repeated calls with the same session_id return the same guest cart."""
        SaleOrder = get_model("SaleOrder")

        cart1 = await SaleOrder.get_or_create_cart(session_id="guest-sess-002", website=self.website)
        cart2 = await SaleOrder.get_or_create_cart(session_id="guest-sess-002", website=self.website)
        self.assertEqual(cart1.id, cart2.id)

    async def test_cart_origin_is_ecommerce(self):
        """Newly created cart has origin='Ecommerce'."""
        SaleOrder = get_model("SaleOrder")

        cart = await SaleOrder.get_or_create_cart(
            session_id="guest-sess-origin",
            contact=self.customer,
            website=self.website,
        )
        self.assertEqual(cart.origin, "Ecommerce")


class TestProductSlugBackfill(TestCase):
    """A catalog that predates the ecommerce install still needs URL slugs.

    The slug is generated in `create`, so products made before this module existed carry
    none — and an empty slug is not cosmetic: the shop grid links to a bare
    `/shop/product/`, the sitemap skips the product, and its page emits no canonical.
    """

    async def test_backfill_gives_a_slug_to_every_product_missing_one(self):
        Product = get_model("Product")

        product = await _create_product("Backfill Test Widget")
        # The state a pre-ecommerce catalog is in.
        await product.update(website_slug="")

        filled = await Product.backfill_website_slugs()
        self.assertGreaterEqual(filled, 1)

        reloaded = await Product.filter(id=product.id).first()
        self.assertEqual(reloaded.website_slug, "backfill-test-widget")

    async def test_backfill_leaves_an_existing_slug_alone(self):
        """It repairs; it never rewrites a URL someone is already linking to."""
        Product = get_model("Product")

        product = await _create_product("Backfill Kept Widget")
        await product.update(website_slug="a-chosen-url")

        await Product.backfill_website_slugs()

        reloaded = await Product.filter(id=product.id).first()
        self.assertEqual(reloaded.website_slug, "a-chosen-url")


# ============================================================================
# Cart Identity — what is, and is not, a shopper's live cart
# ============================================================================


class TestCartIdentity(TestCase):
    """A cart is what the storefront created, never merely an order that looks like one.

    Resolving the cart as "newest Quote-state order with origin='Ecommerce'" meant a
    back-office order shaped that way became the customer's live basket the next time
    they opened the shop — duplicating a past web order (a normal way to draft a repeat
    quotation) handed its lines straight to their cart.
    """

    async def setUp(self):
        self.customer = await _create_contact(
            "Identity Test Customer",
            email="identity_test@example.com",
            entity_type="Person",
        )
        self.product = await _create_product("Identity Product")
        self.variant = await _get_default_variant(self.product)
        self.currency = await _ensure_currency("USD")
        self.company = await _get_or_create_company(
            "Identity Test Co",
            "identity_test_co",
            self.currency,
        )
        self.pricelist = await _create_pricelist(
            "Identity Test Pricelist",
            self.currency,
            company=self.company,
        )
        self.website = await _create_website(
            "Identity Test Site",
            company=self.company,
            shop_pricelist=self.pricelist,
        )

    async def _add_line(self, order, qty=1):
        SaleOrderLine = get_model("SaleOrderLine")
        await SaleOrderLine.create(
            order=order,
            product_variant=self.variant.id,
            quantity=qty,
            unit_price=10.0,
            description="Identity line",
        )

    async def test_new_cart_is_marked_as_a_cart(self):
        """The storefront is the only thing that mints cart identity."""
        SaleOrder = get_model("SaleOrder")

        cart = await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)
        self.assertTrue(cart.is_cart)

    async def test_back_office_quote_is_not_the_customers_cart(self):
        """A quotation a salesperson raises for this customer stays a quotation."""
        SaleOrder = get_model("SaleOrder")

        quote = await SaleOrder.create(
            contact=self.customer.id,
            company=self.company.id,
            pricelist=self.pricelist.id,
        )
        await self._add_line(quote[0], qty=7)

        cart = await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)
        self.assertNotEqual(cart.id, quote[0].id)
        await cart.fetch_related("lines")
        self.assertFalse(cart.lines)

    async def test_duplicating_a_web_order_does_not_create_a_cart(self):
        """Duplicate on a storefront order copies the paperwork, not the basket."""
        SaleOrder = get_model("SaleOrder")

        cart = await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)
        await self._add_line(cart, qty=3)

        copy = await cart.clone()

        self.assertFalse(copy.is_cart)
        self.assertFalse(copy.ecommerce_session_id)
        # The shopper still has exactly the cart they were filling.
        resolved = await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)
        self.assertEqual(resolved.id, cart.id)

    async def test_confirmed_order_stops_being_a_cart(self):
        """After checkout the next visit starts an empty basket, not the paid order."""
        SaleOrder = get_model("SaleOrder")

        cart = await SaleOrder.get_or_create_cart(
            session_id="identity-sess-001", website=self.website
        )
        await self._add_line(cart, qty=1)
        await cart.action_confirm()

        confirmed = await SaleOrder.filter(id=cart.id).first()
        self.assertFalse(confirmed.is_cart)
        self.assertEqual(confirmed.state, "Confirmed")

        fresh = await SaleOrder.get_or_create_cart(
            session_id="identity-sess-001", website=self.website
        )
        self.assertNotEqual(fresh.id, cart.id)
        await fresh.fetch_related("lines")
        self.assertFalse(fresh.lines)

    async def test_cart_line_carries_the_products_unit_of_measure(self):
        """A line created outside the form still knows what its quantity counts."""
        SaleOrder = get_model("SaleOrder")

        cart = await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)
        await self._add_line(cart, qty=2)

        await cart.fetch_related("lines", "lines__uom")
        line = (cart.lines or [])[0]
        self.assertIsNotNone(line.uom)
        await self.product.fetch_related("uom")
        self.assertEqual(line.uom.id, self.product.uom.id)


# ============================================================================
# Cart Merge
# ============================================================================


class TestCartMerge(TestCase):
    """Test merging a guest session cart into a logged-in user's cart."""

    async def setUp(self):
        self.customer = await _create_contact(
            "Merge Test Customer",
            email="merge_test@example.com",
            entity_type="Person",
        )
        self.product = await _create_product("Merge Product")
        self.variant = await _get_default_variant(self.product)
        self.currency = await _ensure_currency("USD")
        self.company = await _get_or_create_company(
            "Merge Test Co",
            "merge_test_co",
            self.currency,
        )
        self.pricelist = await _create_pricelist(
            "Merge Test Pricelist",
            self.currency,
            company=self.company,
        )
        self.website = await _create_website(
            "Merge Test Site",
            company=self.company,
            shop_pricelist=self.pricelist,
        )

    async def _add_line(self, cart, variant, qty=1, price=10.0):
        SaleOrderLine = get_model("SaleOrderLine")
        variant_id = variant.id
        await SaleOrderLine.create(
            order=cart,
            product_variant=variant_id,
            quantity=qty,
            unit_price=price,
            description="Test line",
        )

    async def test_merge_guest_cart_into_user_cart(self):
        """Guest lines appear in the user's cart after merge."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        guest_cart = await SaleOrder.get_or_create_cart(session_id="merge-sess-001", website=self.website)
        await self._add_line(guest_cart, self.variant, qty=2)

        user_cart = await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)

        merged = await SaleOrder.merge_guest_cart("merge-sess-001", self.customer)
        self.assertIsNotNone(merged)

        await merged.fetch_related("lines")
        has_variant = any(l.product_variant.id == self.variant.id for l in (merged.lines or []))
        self.assertTrue(has_variant)

    async def test_merge_combines_quantities_for_same_variant(self):
        """If both carts have the same variant, quantities are summed."""
        SaleOrder = get_model("SaleOrder")

        guest_cart = await SaleOrder.get_or_create_cart(session_id="merge-sess-002", website=self.website)
        await self._add_line(guest_cart, self.variant, qty=3)

        user_cart = await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)
        await self._add_line(user_cart, self.variant, qty=2)

        merged = await SaleOrder.merge_guest_cart("merge-sess-002", self.customer)
        await merged.fetch_related("lines")

        # Find the line matching our variant
        for line in merged.lines or []:
            if line.product_variant.id == self.variant.id:
                self.assertEqual(line.quantity, 5)
                break
        else:
            raise AssertionError("Expected variant line not found in merged cart")

    async def test_merge_cancels_guest_cart(self):
        """After merge the guest cart is moved to Cancelled state."""
        SaleOrder = get_model("SaleOrder")

        guest_cart = await SaleOrder.get_or_create_cart(session_id="merge-sess-003", website=self.website)
        await self._add_line(guest_cart, self.variant, qty=1)

        await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)
        await SaleOrder.merge_guest_cart("merge-sess-003", self.customer)

        refreshed_guest = await SaleOrder.filter(id=guest_cart.id).first()
        self.assertEqual(refreshed_guest.state, "Cancelled")

    async def test_merge_handles_empty_guest_cart(self):
        """Merging an empty guest cart does not raise an error."""
        SaleOrder = get_model("SaleOrder")

        guest_cart = await SaleOrder.get_or_create_cart(session_id="merge-sess-004", website=self.website)
        await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)

        # Should not raise
        merged = await SaleOrder.merge_guest_cart("merge-sess-004", self.customer)
        self.assertIsNotNone(merged)

    async def test_merge_transfers_unique_lines(self):
        """Lines for variants only in the guest cart are added to the user cart."""
        SaleOrder = get_model("SaleOrder")

        product2 = await _create_product("Merge Product 2")
        variant2 = await _get_default_variant(product2)

        guest_cart = await SaleOrder.get_or_create_cart(session_id="merge-sess-005", website=self.website)
        await self._add_line(guest_cart, variant2, qty=1)

        user_cart = await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)
        await self._add_line(user_cart, self.variant, qty=1)

        merged = await SaleOrder.merge_guest_cart("merge-sess-005", self.customer)
        await merged.fetch_related("lines")

        variant_ids = set()
        for line in merged.lines or []:
            variant_ids.add(line.product_variant.id)

        self.assertIn(self.variant.id, variant_ids)
        self.assertIn(variant2.id, variant_ids)

    async def test_get_or_create_cart_auto_merges_guest_on_login(self):
        """The real login path: resolving a cart with BOTH the guest session cookie and a
        contact folds the guest cart in automatically — no explicit merge_guest_cart call."""
        SaleOrder = get_model("SaleOrder")

        guest_cart = await SaleOrder.get_or_create_cart(session_id="auto-merge-001", website=self.website)
        await self._add_line(guest_cart, self.variant, qty=2)

        # First authenticated request after login carries the lingering guest cookie.
        user_cart = await SaleOrder.get_or_create_cart(
            session_id="auto-merge-001", contact=self.customer, website=self.website
        )
        await user_cart.fetch_related("lines")

        self.assertTrue(any(l.product_variant_id == self.variant.id for l in (user_cart.lines or [])))
        self.assertEqual(user_cart.contact_id, self.customer.id)

        # Idempotent: resolving again with the same cookie doesn't create/duplicate a cart.
        again = await SaleOrder.get_or_create_cart(
            session_id="auto-merge-001", contact=self.customer, website=self.website
        )
        self.assertEqual(again.id, user_cart.id)
        await again.fetch_related("lines")
        qty = sum(l.quantity or 0 for l in (again.lines or []) if l.product_variant_id == self.variant.id)
        self.assertEqual(qty, 2)

    async def test_get_or_create_cart_auto_merge_combines_existing_cart(self):
        """Guest items merge into a pre-existing user cart at login (quantities summed)."""
        SaleOrder = get_model("SaleOrder")

        # User already has an active cart.
        user_cart = await SaleOrder.get_or_create_cart(contact=self.customer, website=self.website)
        await self._add_line(user_cart, self.variant, qty=1)

        # Guest cart under a session cookie.
        guest_cart = await SaleOrder.get_or_create_cart(session_id="auto-merge-002", website=self.website)
        await self._add_line(guest_cart, self.variant, qty=4)

        # Login: resolve with contact + cookie.
        resolved = await SaleOrder.get_or_create_cart(
            session_id="auto-merge-002", contact=self.customer, website=self.website
        )
        self.assertEqual(resolved.id, user_cart.id)
        await resolved.fetch_related("lines")
        qty = sum(l.quantity or 0 for l in (resolved.lines or []) if l.product_variant_id == self.variant.id)
        self.assertEqual(qty, 5)

        refreshed_guest = await SaleOrder.filter(id=guest_cart.id).first()
        self.assertEqual(refreshed_guest.state, "Cancelled")


# ============================================================================
# Checkout Contact
# ============================================================================


class TestCheckoutContact(TestCase):
    """Test set_checkout_contact replacing placeholder guest contact."""

    async def setUp(self):
        self.customer = await _create_contact(
            "Checkout Customer",
            email="checkout@example.com",
            entity_type="Person",
        )
        self.shipping = await _create_contact(
            "Shipping Address",
            entity_type="Person",
        )
        self.currency = await _ensure_currency("USD")
        self.company = await _get_or_create_company(
            "Checkout Test Co",
            "checkout_test_co",
            self.currency,
        )
        self.pricelist = await _create_pricelist(
            "Checkout Test Pricelist",
            self.currency,
            company=self.company,
        )
        self.website = await _create_website(
            "Checkout Test Site",
            company=self.company,
            shop_pricelist=self.pricelist,
        )

    async def test_set_checkout_contact_replaces_guest(self):
        """Placeholder contact is replaced with the real customer."""
        SaleOrder = get_model("SaleOrder")

        cart = await SaleOrder.get_or_create_cart(session_id="checkout-sess-001", website=self.website)
        await cart.set_checkout_contact(self.customer)

        refreshed = await SaleOrder.filter(id=cart.id).first()
        contact_id = refreshed.contact.id
        self.assertEqual(contact_id, self.customer.id)

    async def test_set_checkout_contact_sets_shipping_address(self):
        """Shipping address is set when provided."""
        SaleOrder = get_model("SaleOrder")

        cart = await SaleOrder.get_or_create_cart(session_id="checkout-sess-002", website=self.website)
        await cart.set_checkout_contact(self.customer, shipping_address=self.shipping)

        refreshed = await SaleOrder.filter(id=cart.id).first()
        delivery_id = refreshed.delivery_address.id
        self.assertEqual(delivery_id, self.shipping.id)


# ============================================================================
# Abandoned Cart
# ============================================================================


class TestAbandonedCart(TestCase):
    """Test abandoned cart recovery email logic."""

    async def setUp(self):
        self.currency = await _ensure_currency("USD")
        self.company = await _get_or_create_company("Abandoned Cart Co", "abandoned_cart_co", self.currency)
        self.pricelist = await _create_pricelist(
            "Abandoned Cart Pricelist",
            self.currency,
            company=self.company,
        )
        self.website = await _create_website(
            "Abandoned Cart Site",
            company=self.company,
            abandoned_cart_recovery=True,
            abandoned_cart_delay=0,  # immediate for testing
            shop_pricelist=self.pricelist,
        )

    async def _make_abandoned_cart(self, email="abandoned@example.com", add_line=True):
        """Create a cart that qualifies as abandoned."""
        SaleOrder = get_model("SaleOrder")
        contact = await _create_contact("Abandoned User", email=email, entity_type="Person")
        cart = await SaleOrder.get_or_create_cart(
            session_id=f"abandon-{contact.id}",
            contact=contact,
            website=self.website,
        )
        if add_line:
            product = await _create_product("Abandoned Prod")
            variant = await _get_default_variant(product)
            SaleOrderLine = get_model("SaleOrderLine")
            await SaleOrderLine.create(
                order=cart,
                product_variant=variant,
                quantity=1,
                unit_price=25.0,
                description="Abandoned line",
            )
        return cart

    async def test_recovery_is_scoped_to_the_cart_s_own_storefront(self):
        """A second shop must not email the first shop's shoppers.

        The job loops every website with recovery enabled and builds the recovery link from
        THAT site's domain. The cart query used to name no website, so each site processed
        every cart in the install — two storefronts meant two emails per shopper, at least one
        linking to a shop they had never visited. Nothing raised; the shopper just got mail
        from a stranger.
        """
        SaleOrder = get_model("SaleOrder")
        other = await _create_website(
            "Other Storefront",
            company=self.company,
            abandoned_cart_recovery=True,
            abandoned_cart_delay=0,
            shop_pricelist=self.pricelist,
        )
        cart = await self._make_abandoned_cart(email="scoped@example.com")
        self.assertEqual(cart.website_id, self.website.id, "the cart records the site that raised it")

        # Disable recovery on the cart's OWN site, leaving only the other one enabled.
        await self.website.update(abandoned_cart_recovery=False)
        await SaleOrder.process_abandoned_carts()

        refreshed = await SaleOrder.filter(id=cart.id).first()
        self.assertFalse(
            refreshed.recovery_email_sent,
            f"website {other.id} emailed a cart raised on website {self.website.id}",
        )

    async def test_abandoned_cart_recovery_email_sent(self):
        """process_abandoned_carts renders the recovery template, queues the email,
        and marks recovery_email_sent on qualifying carts."""
        SaleOrder = get_model("SaleOrder")
        Message = get_model("Message")

        cart = await self._make_abandoned_cart()

        # delay=0 → every abandoned Ecommerce quote qualifies immediately.
        await SaleOrder.process_abandoned_carts()

        refreshed = await SaleOrder.filter(id=cart.id).first()
        # The default template ships in data/email_templates.yaml, so the send
        # path resolves it, queues a Message, and flags the cart.
        self.assertTrue(refreshed.recovery_email_sent)
        self.assertIsNotNone(refreshed.recovery_email_sent_at)

        # A queued outbound email should now exist for this cart.
        queued = await Message.filter(
            tracking_identifier=f"abandoned_cart_{cart.id}",
            delivery_channel="Email",
        ).first()
        self.assertIsNotNone(queued)
        self.assertEqual(queued.send_state, "Queued")

    async def test_recovery_email_not_sent_twice(self):
        """A cart with recovery_email_sent=True is not processed again."""
        SaleOrder = get_model("SaleOrder")

        cart = await self._make_abandoned_cart(email="notwice@example.com")
        await cart.update(recovery_email_sent=True)

        # Running again should skip this cart
        await SaleOrder.process_abandoned_carts()

        refreshed = await SaleOrder.filter(id=cart.id).first()
        self.assertTrue(refreshed.recovery_email_sent)

    async def test_empty_cart_skipped(self):
        """Carts with no order lines are skipped by the recovery process."""
        SaleOrder = get_model("SaleOrder")

        cart = await self._make_abandoned_cart(email="empty@example.com", add_line=False)
        await SaleOrder.process_abandoned_carts()

        refreshed = await SaleOrder.filter(id=cart.id).first()
        self.assertFalse(refreshed.recovery_email_sent)

    async def test_guest_contact_email_skipped(self):
        """Carts with the placeholder guest@ecommerce.local email are skipped."""
        SaleOrder = get_model("SaleOrder")

        # Create a cart with the guest placeholder contact
        cart = await SaleOrder.get_or_create_cart(
            session_id="abandon-guest-test",
            website=self.website,
        )
        # Add a line so it is not skipped for being empty
        product = await _create_product("Guest Abandon Prod")
        variant = await _get_default_variant(product)
        SaleOrderLine = get_model("SaleOrderLine")
        await SaleOrderLine.create(
            order=cart,
            product_variant=variant,
            quantity=1,
            unit_price=15.0,
            description="Guest line",
        )

        await SaleOrder.process_abandoned_carts()

        refreshed = await SaleOrder.filter(id=cart.id).first()
        self.assertFalse(refreshed.recovery_email_sent)


# ============================================================================
# Wishlist
# ============================================================================


class TestWishlist(TestCase):
    """Test wishlist get_or_create and item addition."""

    async def setUp(self):
        self.customer = await _create_contact(
            "Wishlist Customer",
            email="wishlist@example.com",
            entity_type="Person",
        )
        self.product = await _create_product("Wishlist Product")
        self.variant = await _get_default_variant(self.product)

    async def test_get_or_create_wishlist_for_contact(self):
        """Calling get_or_create twice returns the same wishlist."""
        Wishlist = get_model("Wishlist")

        wl1 = await Wishlist.get_or_create(contact=self.customer)
        wl2 = await Wishlist.get_or_create(contact=self.customer)
        self.assertEqual(wl1.id, wl2.id)

    async def test_wishlist_item_added(self):
        """A WishlistItem links to the correct wishlist."""
        Wishlist = get_model("Wishlist")
        WishlistItem = get_model("WishlistItem")

        wl = await Wishlist.get_or_create(contact=self.customer)
        item = await WishlistItem.create(wishlist=wl, product_variant=self.variant)

        wishlist_id = item.wishlist.id
        self.assertEqual(wishlist_id, wl.id)

    async def test_guest_without_session_returns_none(self):
        """Anonymous user with no session_id gets None."""
        Wishlist = get_model("Wishlist")

        result = await Wishlist.get_or_create(contact=None, session_id=None)
        self.assertIsNone(result)

    async def test_guest_wishlist_persists_by_session(self):
        """A guest (no contact) with a session gets a persistent wishlist that is stable
        across calls — so items saved before signing in aren't lost."""
        Wishlist = get_model("Wishlist")

        wl1 = await Wishlist.get_or_create(session_id="wl-guest-001")
        self.assertIsNotNone(wl1)
        wl2 = await Wishlist.get_or_create(session_id="wl-guest-001")
        self.assertEqual(wl1.id, wl2.id)

    async def test_guest_wishlist_merges_into_user_on_login(self):
        """Saved-while-anonymous items move into the shopper's own wishlist at login, and
        the guest wishlist is removed."""
        Wishlist = get_model("Wishlist")
        WishlistItem = get_model("WishlistItem")

        guest_wl = await Wishlist.get_or_create(session_id="wl-merge-001")
        await WishlistItem.create(wishlist=guest_wl, product_variant=self.variant)

        # Login: contact + lingering guest session.
        user_wl = await Wishlist.get_or_create(contact=self.customer, session_id="wl-merge-001")
        await user_wl.fetch_related("items")

        self.assertEqual(user_wl.contact_id, self.customer.id)
        self.assertTrue(any(i.product_variant_id == self.variant.id for i in (user_wl.items or [])))

        gone = await Wishlist.filter(id=guest_wl.id).first()
        self.assertIsNone(gone)

    async def test_guest_wishlist_merge_dedups_existing_variant(self):
        """A product saved in BOTH the guest and user wishlists appears once after merge."""
        Wishlist = get_model("Wishlist")
        WishlistItem = get_model("WishlistItem")

        user_wl0 = await Wishlist.get_or_create(contact=self.customer)
        await WishlistItem.create(wishlist=user_wl0, product_variant=self.variant)

        guest_wl = await Wishlist.get_or_create(session_id="wl-dedup-001")
        await WishlistItem.create(wishlist=guest_wl, product_variant=self.variant)

        user_wl = await Wishlist.get_or_create(contact=self.customer, session_id="wl-dedup-001")
        await user_wl.fetch_related("items")

        count = len([i for i in (user_wl.items or []) if i.product_variant_id == self.variant.id])
        self.assertEqual(count, 1)


# ============================================================================
# Multi-Company
# ============================================================================


class TestEcommerceMultiCompany(TestCase):
    """Test multi-company isolation for carts and reviews."""

    async def setUp(self):
        self.usd = await _ensure_currency("USD")
        self.eur = await _ensure_currency("EUR", symbol="E")

        self.company_a = await _get_or_create_company(
            "Ecom Company A",
            "ecom_co_a",
            self.usd,
        )
        self.company_b = await _get_or_create_company(
            "Ecom Company B",
            "ecom_co_b",
            self.eur,
        )

        self.pricelist_a = await _create_pricelist(
            "Ecom Pricelist A",
            self.usd,
            company=self.company_a,
        )
        self.pricelist_b = await _create_pricelist(
            "Ecom Pricelist B",
            self.eur,
            company=self.company_b,
        )

        self.website_a = await _create_website(
            "Ecom Site A",
            company=self.company_a,
            shop_pricelist=self.pricelist_a,
        )
        self.website_b = await _create_website(
            "Ecom Site B",
            company=self.company_b,
            shop_pricelist=self.pricelist_b,
        )

        self.customer = await _create_contact(
            "Multi Co Customer",
            email="multi_co@example.com",
            entity_type="Person",
        )

    async def test_cart_inherits_website_company(self):
        """Cart created through a website inherits that website's company."""
        SaleOrder = get_model("SaleOrder")

        cart = await SaleOrder.get_or_create_cart(
            session_id="mc-sess-a",
            contact=self.customer,
            website=self.website_a,
        )

        company_id = cart.company.id
        self.assertEqual(company_id, self.company_a.id)

    async def test_cart_from_company_a_website_not_visible_to_company_b(self):
        """A cart belonging to company A is not visible when company B is active."""
        SaleOrder = get_model("SaleOrder")

        cart_a = await SaleOrder.get_or_create_cart(
            session_id="mc-sess-isolate",
            contact=self.customer,
            website=self.website_a,
        )

        env = env_ctx.get()
        original = env.active_company_ids

        try:
            env.active_company_ids = [self.company_b.id]
            found = await SaleOrder.filter(id=cart_a.id).first()
            self.assertIsNone(found)
        finally:
            env.active_company_ids = original

    async def test_review_belongs_to_website_company(self):
        """A review created with a company is scoped to that company."""
        ProductReview = get_model("ProductReview")

        product = await _create_product("MC Review Product", company=self.company_a)

        review = await ProductReview.create(
            product=product,
            author_name="MC Reviewer",
            rating=4,
            body="Company A review",
            company=self.company_a,
        )

        await review.fetch_related("company")
        company_id = review.company.id
        self.assertEqual(company_id, self.company_a.id)

        env = env_ctx.get()
        original = env.active_company_ids

        try:
            env.active_company_ids = [self.company_b.id]
            found = await ProductReview.filter(id=review.id).first()
            self.assertIsNone(found)
        finally:
            env.active_company_ids = original


# ============================================================================
# Multi-Currency
# ============================================================================


class TestEcommerceMultiCurrency(TestCase):
    """Test that carts inherit currency and pricelist from the website."""

    async def setUp(self):
        self.usd = await _ensure_currency("USD")
        self.eur = await _ensure_currency("EUR", symbol="E")

        self.company = await _get_or_create_company(
            "Currency Test Co",
            "cur_test_co",
            self.usd,
        )

        self.pricelist_usd = await _create_pricelist(
            "USD Pricelist Ecom",
            self.usd,
            company=self.company,
        )
        self.pricelist_eur = await _create_pricelist(
            "EUR Pricelist Ecom",
            self.eur,
            company=self.company,
        )

        self.website = await _create_website(
            "Currency Test Site",
            company=self.company,
            shop_pricelist=self.pricelist_eur,
            shop_currency=self.eur,
        )

        self.customer = await _create_contact(
            "Currency Customer",
            email="currency@example.com",
            entity_type="Person",
        )

    async def test_cart_currency_set_from_website_shop_currency(self):
        """Cart currency matches the website's shop_currency."""
        SaleOrder = get_model("SaleOrder")

        cart = await SaleOrder.get_or_create_cart(
            session_id="cur-sess-001",
            contact=self.customer,
            website=self.website,
        )

        currency_id = cart.currency.id
        self.assertEqual(currency_id, self.eur.id)

    async def test_cart_pricelist_set_from_website_shop_pricelist(self):
        """Cart pricelist matches the website's shop_pricelist."""
        SaleOrder = get_model("SaleOrder")

        cart = await SaleOrder.get_or_create_cart(
            session_id="cur-sess-002",
            contact=self.customer,
            website=self.website,
        )

        pricelist_id = cart.pricelist.id
        self.assertEqual(pricelist_id, self.pricelist_eur.id)

    async def test_guest_and_logged_in_cart_same_currency(self):
        """Merging guest cart preserves the user cart's currency."""
        SaleOrder = get_model("SaleOrder")

        # Guest cart on EUR website
        guest_cart = await SaleOrder.get_or_create_cart(
            session_id="cur-merge-001",
            website=self.website,
        )

        # User cart on same website
        user_cart = await SaleOrder.get_or_create_cart(
            contact=self.customer,
            website=self.website,
        )

        product = await _create_product("Currency Merge Prod")
        variant = await _get_default_variant(product)
        SaleOrderLine = get_model("SaleOrderLine")
        await SaleOrderLine.create(
            order=guest_cart,
            product_variant=variant,
            quantity=1,
            unit_price=50.0,
            description="Guest EUR line",
        )

        merged = await SaleOrder.merge_guest_cart("cur-merge-001", self.customer)

        if merged:
            currency_id = merged.currency.id
            user_currency_id = user_cart.currency.id
            self.assertEqual(currency_id, user_currency_id)


class TestCartPricelistPrecedence(TestCase):
    """Cart pricelist resolves related-company → contact's own → website.shop_pricelist."""

    async def setUp(self):
        self.usd = await _ensure_currency("USD")
        self.company = await _get_or_create_company("PL Precedence Co", "pl_prec_co", self.usd)
        self.web_pl = await _create_pricelist("Web Default PL", self.usd, company=self.company)
        self.contact_pl = await _create_pricelist("Contact PL", self.usd, company=self.company)
        self.parent_pl = await _create_pricelist("Parent Co PL", self.usd, company=self.company)

        self.website = await _create_website(
            "PL Precedence Site",
            company=self.company,
            shop_pricelist=self.web_pl,
            shop_currency=self.usd,
        )

    async def test_contact_pricelist_wins_over_website(self):
        """A customer's own pricelist beats the storefront default."""
        SaleOrder = get_model("SaleOrder")
        customer = await _create_contact(
            "Own PL Customer",
            email="ownpl@example.com",
            entity_type="Person",
            pricelist=self.contact_pl,
        )
        cart = await SaleOrder.get_or_create_cart(
            session_id="pl-prec-001", contact=customer, website=self.website
        )
        self.assertEqual(cart.pricelist.id, self.contact_pl.id)

    async def test_related_company_pricelist_wins_over_contact(self):
        """The related company's (parent's) pricelist beats the contact's own."""
        SaleOrder = get_model("SaleOrder")
        parent = await _create_contact(
            "Parent Org",
            email="parentorg@example.com",
            entity_type="Company",
            pricelist=self.parent_pl,
        )
        customer = await _create_contact(
            "Child Person",
            email="childpl@example.com",
            entity_type="Person",
            parent=parent.id,
            pricelist=self.contact_pl,
        )
        cart = await SaleOrder.get_or_create_cart(
            session_id="pl-prec-002", contact=customer, website=self.website
        )
        self.assertEqual(cart.pricelist.id, self.parent_pl.id)

    async def test_guest_falls_back_to_website_pricelist(self):
        """A contact with no pricelist (and no related company) uses the storefront default."""
        SaleOrder = get_model("SaleOrder")
        customer = await _create_contact(
            "No PL Customer", email="nopl@example.com", entity_type="Person"
        )
        cart = await SaleOrder.get_or_create_cart(
            session_id="pl-prec-003", contact=customer, website=self.website
        )
        self.assertEqual(cart.pricelist.id, self.web_pl.id)


class TestConfigurableCartAdd(TestCase):
    """The storefront add-to-cart resolves a configurable selection into a concrete
    variant + line data via EcommerceCartController._resolve_configured_variant — the
    same partition/validation the backend configurator applies, at the cart door."""

    async def _setup(self):
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")

        color = await ProductAttribute.create(name="Shop Colour", default_create_variant="Dynamic")
        red = await ProductAttributeValue.create(attribute=color, name="Red", price_extra=5.0)
        blue = await ProductAttributeValue.create(attribute=color, name="Blue")
        gift = await ProductAttribute.create(name="Shop Gift", default_create_variant="Never")
        gift_yes = await ProductAttributeValue.create(attribute=gift, name="Gift Box", price_extra=3.0)
        eng = await ProductAttribute.create(name="Shop Engraving", default_create_variant="Never")
        eng_val = await ProductAttributeValue.create(attribute=eng, name="Text", is_custom=True)

        product = await Product.create(
            name="Shop Configurable Tee", track_inventory=False, sale_price=20.0,
            sale_allowed=True, has_variants=True, website_published=True,
        )
        await Line.create(product=product, attribute=color, value_ids=[["link", red.id], ["link", blue.id]])
        await Line.create(product=product, attribute=gift, value_ids=[["link", gift_yes.id]])
        await Line.create(product=product, attribute=eng, value_ids=[["link", eng_val.id]])
        product = await Product.filter(id=product.id).first()
        return product, red, blue, gift_yes, eng_val

    def _controller(self):
        from fullfinity.modules.ecommerce.routes.cart_api import EcommerceCartController
        return EcommerceCartController()

    async def test_resolves_variant_options_and_surcharge(self):
        product, red, blue, gift_yes, eng_val = await self._setup()
        ctrl = self._controller()
        data, err = await ctrl._resolve_configured_variant(
            product.id, [red.id, gift_yes.id, eng_val.id], {str(eng_val.id): "Happy"}
        )
        self.assertIsNone(err)
        await data["variant"].fetch_related("attribute_values")
        self.assertEqual(
            frozenset(av.id for av in data["variant"].attribute_values), frozenset([red.id])
        )
        self.assertEqual({v.id for v in data["no_variant_values"]}, {gift_yes.id, eng_val.id})
        self.assertEqual(data["custom_values"], {str(eng_val.id): "Happy"})
        self.assertTrue(data["has_options"])

        # The line the cart adds derives its text and price from what was chosen — the same
        # computes a quote typed in the backend runs, not a second answer in the route.
        contact = await get_model("Contact").create(name="Configurable Cart Shopper")
        cart = (await get_model("SaleOrder").create(contact=contact.id, origin="Ecommerce"))[0]
        refused = await ctrl._add_variant_to_cart(cart, data["variant"], 2, data)
        self.assertIsNone(refused)
        line = await get_model("SaleOrderLine").filter(order=cart.id).first()
        # Only the line-carried (Never) Gift Box's 3.0 rides on the line. Red's 5.0 defines
        # the variant, so it is already inside the variant's list price (20 + 5) — adding it
        # on the line as well charged it twice.
        self.assertEqual(line.option_price_extra, 3.0)
        self.assertEqual(line.unit_price, 28.0)
        self.assertIn("Happy", line.description)
        self.assertIn("Gift Box", line.description)

    async def test_missing_attribute_rejected(self):
        product, red, blue, gift_yes, eng_val = await self._setup()
        ctrl = self._controller()
        data, err = await ctrl._resolve_configured_variant(product.id, [red.id], None)
        self.assertIsNone(data)
        self.assertIsNotNone(err)

    async def test_blank_custom_rejected(self):
        product, red, blue, gift_yes, eng_val = await self._setup()
        ctrl = self._controller()
        data, err = await ctrl._resolve_configured_variant(
            product.id, [red.id, gift_yes.id, eng_val.id], {str(eng_val.id): "  "}
        )
        self.assertIsNone(data)
        self.assertIsNotNone(err)


# ---------------------------------------------------------------------------
# SEO fields (per-product / per-category)
# ---------------------------------------------------------------------------


class TestEcommerceSEO(TestCase):
    async def test_product_seo_fields_persist_and_default(self):
        product = await _create_product(
            "SEO Widget",
            website_meta_title="Buy SEO Widget",
            website_meta_description="The widget crawlers love.",
            website_meta_keywords="widget, seo",
            website_seo_noindex=True,
        )
        Product = get_model("Product")
        fetched = await Product.filter(id=product.id).first()
        self.assertEqual(fetched.website_meta_title, "Buy SEO Widget")
        self.assertEqual(fetched.website_meta_description, "The widget crawlers love.")
        self.assertEqual(fetched.website_meta_keywords, "widget, seo")
        self.assertTrue(fetched.website_seo_noindex)

        # A plain product must default noindex False and expose the new fields as falsy.
        plain = await _create_product("Plain Widget")
        pf = await Product.filter(id=plain.id).first()
        self.assertFalse(pf.website_seo_noindex)
        self.assertIn(pf.website_og_image, (None, "", 0))
        self.assertIn(pf.website_meta_keywords, (None, ""))

    async def test_category_seo_fields_persist_and_default(self):
        EcommerceCategory = get_model("EcommerceCategory")
        cat = await EcommerceCategory.create(
            name="Gadgets",
            slug="gadgets-seo",
            meta_title="All Gadgets",
            meta_description="Every gadget we sell.",
            meta_keywords="gadgets",
            seo_noindex=True,
        )
        fetched = await EcommerceCategory.filter(id=cat[0].id if hasattr(cat, "__getitem__") else cat.id).first()
        self.assertEqual(fetched.meta_title, "All Gadgets")
        self.assertEqual(fetched.meta_keywords, "gadgets")
        self.assertTrue(fetched.seo_noindex)

        plain = await EcommerceCategory.create(name="Plain Cat", slug="plain-cat-seo")
        pf = await EcommerceCategory.filter(
            id=plain[0].id if hasattr(plain, "__getitem__") else plain.id
        ).first()
        self.assertFalse(pf.seo_noindex)
        self.assertIn(pf.og_image, (None, "", 0))

    async def test_noindexed_product_excluded_from_sitemap_filter(self):
        """The sitemap query lists only published products that aren't flagged noindex —
        a product with website_seo_noindex renders a noindex meta, so it must not appear."""
        Product = get_model("Product")
        await _create_product(
            "Sitemap Visible", website_published=True, website_seo_noindex=False, website_slug="sitemap-visible"
        )
        await _create_product(
            "Sitemap Hidden", website_published=True, website_seo_noindex=True, website_slug="sitemap-hidden"
        )
        # Exactly the filter collect_content_sitemap_urls uses.
        slugs = {
            p.website_slug
            for p in await Product.filter(website_published=True, website_seo_noindex=False).all()
        }
        self.assertIn("sitemap-visible", slugs)
        self.assertNotIn("sitemap-hidden", slugs)


class TestPreorderPolicyIsSetOnTheProductAndWidenedPerVariant(TestCase):
    """The shop sets pre-order once on the product; a variant can open it for itself.

    It used to exist ONLY on the variant, so turning pre-order on for a product meant
    opening every variant in turn. The pair resolves by OR rather than the lead time's
    "blank = inherit" shape, because a Boolean is never nullable here — an unticked box
    cannot mean "unset", so it means "this variant adds nothing".
    """

    async def _variant(self, name, product_flag=False, variant_flag=False):
        product = await get_model("Product").create(
            name=f"Preorder {name}", allow_preorder=product_flag
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if variant_flag:
            await variant.update(allow_preorder=True)
        return await get_model("ProductVariant").filter(id=variant.id).bypass_cache().first()

    async def test_the_products_policy_reaches_an_untouched_variant(self):
        """The regression: nobody opened the variant, and pre-order still applies."""
        variant = await self._variant("Product On", product_flag=True)

        self.assertTrue(await variant._resolve_allow_preorder())

    async def test_a_variant_can_open_preorder_for_itself(self):
        """The size that sold out gets backordered without opening the whole product."""
        variant = await self._variant("Variant On", product_flag=False, variant_flag=True)

        self.assertTrue(await variant._resolve_allow_preorder())

    async def test_neither_set_means_no_preorder(self):
        variant = await self._variant("Both Off")

        self.assertFalse(await variant._resolve_allow_preorder())


# ============================================================================
# Checkout retries and the shipping choice
# ============================================================================


class TestCheckoutAddressReuse(TestCase):
    """Checkout is retried in real life — a declined card, a refresh, a second click on
    Place Order. Each attempt used to leave another copy of the same address on the
    customer, so their address picker filled up with duplicates of itself."""

    async def setUp(self):
        self.customer = await _create_contact(
            "Retry Customer", email="retry@example.com", entity_type="Person",
        )
        self.address = {
            "name": "Retry Customer",
            "street": "5 Retry Road",
            "street2": "",
            "city": "Testville",
            "zip": "55555",
            "phone": "555",
            "country": "",
            "state": "",
        }

    def _controller(self):
        from fullfinity.modules.ecommerce.routes.checkout import EcommerceCheckoutController

        return EcommerceCheckoutController()

    async def test_the_same_address_is_reused_across_attempts(self):
        """Three attempts, one address — wherever that address ended up living."""
        Contact = get_model("Contact")
        controller = self._controller()

        first = await controller._build_address_contact(
            self.customer, self.address, is_shipping=True, is_billing=True, saved=True,
        )
        second = await controller._build_address_contact(
            self.customer, self.address, is_shipping=True, is_billing=True, saved=True,
        )
        third = await controller._build_address_contact(
            self.customer, self.address, is_shipping=True, is_billing=True, saved=True,
        )

        self.assertEqual(first.id, second.id)
        self.assertEqual(second.id, third.id)
        children = await Contact.filter(parent=self.customer.id, entity_type="Address").all()
        self.assertEqual(len(children), 0, "a retried checkout duplicated the address")

    async def test_a_different_address_is_still_a_new_one(self):
        Contact = get_model("Contact")
        controller = self._controller()

        # The first lands on the customer; a genuinely different one becomes a child.
        await controller._build_address_contact(self.customer, self.address, is_shipping=True, saved=True)
        other = dict(self.address, street="9 Somewhere Else")
        await controller._build_address_contact(self.customer, other, is_shipping=True, saved=True)

        children = await Contact.filter(parent=self.customer.id, entity_type="Address").all()
        self.assertEqual(len(children), 1)

    async def test_purposes_accumulate_onto_the_one_row(self):
        """An address first used for delivery and later for invoicing stays ONE row
        carrying both — the reason the purposes are independent flags."""
        controller = self._controller()

        # saved=False keeps it off the customer's own record, so both calls resolve to the
        # same child — the row purposes accumulate onto.
        first = await controller._build_address_contact(
            self.customer, self.address, is_shipping=True, is_billing=False, saved=False,
        )
        again = await controller._build_address_contact(
            self.customer, self.address, is_shipping=False, is_billing=True, saved=False,
        )

        self.assertEqual(first.id, again.id)
        self.assertTrue(again.is_shipping)
        self.assertTrue(again.is_billing)
        self.assertEqual(again.name, "5 Retry Road, Testville", "an address is named for its place")


class TestCheckoutAddressNaming(TestCase):
    """A contact's display name is "{parent}, {name}", so an address record named after
    the customer reads as "User A, User A" everywhere it appears — the address picker,
    the order, the delivery note. An address is named for the PLACE; a person's first
    address is simply their own address."""

    async def setUp(self):
        self.customer = await _create_contact(
            "User A", email="usera@example.com", entity_type="Person",
        )
        self.address = {
            "name": "User A",
            "street": "12 Kalp Desire",
            "street2": "",
            "city": "Vadodara",
            "zip": "390023",
            "phone": "555",
            "country": "",
            "state": "",
        }

    def _controller(self):
        from fullfinity.modules.ecommerce.routes.checkout import EcommerceCheckoutController

        return EcommerceCheckoutController()

    async def test_a_first_address_lands_on_the_customer_not_under_them(self):
        Contact = get_model("Contact")

        address = await self._controller()._build_address_contact(
            self.customer, self.address, is_shipping=True, is_billing=True, saved=True,
        )

        self.assertEqual(address.id, self.customer.id, "the customer's first address became a child of themselves")
        children = await Contact.filter(parent=self.customer.id, entity_type="Address").all()
        self.assertEqual(len(children), 0)

        customer = await Contact.filter(id=self.customer.id).first()
        self.assertEqual(customer.street, "12 Kalp Desire")
        self.assertEqual(customer.city, "Vadodara")
        await customer.get_display_name()
        self.assertEqual(customer.display_name, "User A")

    async def test_a_second_address_is_named_for_the_place(self):
        Contact = get_model("Contact")
        controller = self._controller()

        await controller._build_address_contact(
            self.customer, self.address, is_shipping=True, saved=True,
        )
        second = dict(self.address, street="9 Other Road", city="Surat")
        child = await controller._build_address_contact(
            self.customer, second, is_shipping=True, saved=True,
        )

        self.assertNotEqual(child.id, self.customer.id)
        self.assertEqual(child.name, "9 Other Road, Surat")
        await child.get_display_name()
        self.assertEqual(child.display_name, "User A, 9 Other Road, Surat")
        self.assertNotIn("User A, User A", child.display_name)

    async def test_a_named_recipient_is_kept(self):
        """Someone else receiving the parcel is worth carrying — that IS the label."""
        controller = self._controller()

        await controller._build_address_contact(self.customer, self.address, is_shipping=True, saved=True)
        gift = dict(self.address, name="Priya Sharma", street="4 Gift Lane", city="Pune")
        child = await controller._build_address_contact(
            self.customer, gift, is_shipping=True, saved=True,
        )

        self.assertEqual(child.name, "Priya Sharma")

    async def test_an_unsaved_address_never_touches_the_customer(self):
        """"Don't keep this one" must not write itself onto their record instead."""
        Contact = get_model("Contact")

        address = await self._controller()._build_address_contact(
            self.customer, self.address, is_shipping=True, saved=False,
        )

        self.assertNotEqual(address.id, self.customer.id)
        customer = await Contact.filter(id=self.customer.id).first()
        self.assertFalse(customer.street, "a one-off address was written onto the customer")


class TestCheckoutAddressPicker(TestCase):
    """What an account created by an admin — address already filled in on the contact
    form — is offered at checkout. That address is where the customer lives and what
    every document prints for them; not offering it back is what made them retype it and
    collect a duplicate of themselves."""

    async def setUp(self):
        self.customer = await _create_contact(
            "Admin-Created Customer", email="made-by-admin@example.com", entity_type="Person",
        )
        await self.customer.update(
            street="D201 Kalp Desire",
            street2="Gotri Laxmipura Road",
            city="Vadodara",
            zip="390023",
            phone="+91 99999 99999",
        )
        self.customer = await get_model("Contact").filter(id=self.customer.id).first()

    def _controller(self):
        from fullfinity.modules.ecommerce.routes.checkout import EcommerceCheckoutController

        return EcommerceCheckoutController()

    async def test_the_address_an_admin_entered_is_offered_first(self):
        entries = await self._controller()._saved_addresses_for(self.customer)

        self.assertTrue(entries, "the customer's own address was not offered at checkout")
        own = entries[0]
        self.assertEqual(own["id"], self.customer.id)
        self.assertEqual(own["street"], "D201 Kalp Desire")
        self.assertEqual(own["city"], "Vadodara")
        # Offered for both purposes: it is simply their address.
        self.assertTrue(own["is_shipping"])
        self.assertTrue(own["is_billing"])

    async def test_ordering_to_it_again_does_not_copy_it(self):
        """Even if the buyer retypes it into "use a new address" instead of picking it."""
        Contact = get_model("Contact")
        typed = {
            "name": "Admin-Created Customer",
            "street": "d201 kalp desire",   # same address, as a human would retype it
            "street2": "Gotri Laxmipura Road",
            "city": "VADODARA",
            "zip": "390023",
            "phone": "",
            "country": "",
            "state": "",
        }

        resolved = await self._controller()._build_address_contact(
            self.customer, typed, is_shipping=True, is_billing=True, saved=True,
        )

        self.assertEqual(resolved.id, self.customer.id)
        children = await Contact.filter(parent=self.customer.id, entity_type="Address").all()
        self.assertEqual(len(children), 0, "retyping their own address created a copy of them")

    async def test_the_admin_entered_address_is_never_overwritten(self):
        """A different delivery address is an addition, not an edit of their record."""
        Contact = get_model("Contact")
        elsewhere = {
            "name": "Admin-Created Customer",
            "street": "7 Race Course Road",
            "street2": "",
            "city": "Vadodara",
            "zip": "390007",
            "phone": "",
            "country": "",
            "state": "",
        }

        child = await self._controller()._build_address_contact(
            self.customer, elsewhere, is_shipping=True, saved=True,
        )

        self.assertNotEqual(child.id, self.customer.id)
        customer = await Contact.filter(id=self.customer.id).first()
        self.assertEqual(customer.street, "D201 Kalp Desire", "checkout overwrote the admin's address")

        entries = await self._controller()._saved_addresses_for(self.customer)
        self.assertEqual([e["id"] for e in entries], [self.customer.id, child.id])

    async def test_a_guest_is_offered_nothing(self):
        self.assertEqual(await self._controller()._saved_addresses_for(None), [])
