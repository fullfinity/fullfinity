# SPDX-License-Identifier: Apache-2.0
"""The storefront's public routes trust nothing a request names.

Every route here runs elevated (a shopper holds no ACL on orders or contacts), so the
route itself is the only thing standing between an id in a JSON body and the record it
names. Each test below pins one place that used to take the id at its word:

- checkout wrote any Contact id onto the order as its delivery/invoice address;
- a guest checkout adopted an existing customer matched by typed email and wrote the
  stranger's address onto them;
- add-to-cart sold unpublished / not-for-sale products by id, and the configurator accepted
  values from other products, duplicates, and revived archived combinations;
- move-to-cart took any wishlist item id, and skipped the shop's availability rules;
- reviews could be posted on any product, any number of times, and "helpful" votes were
  unlimited for an anonymous caller.

Run: ./fullfinity-server -c config.yaml test --module ecommerce -k request_trust
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class _StubRequest:
    """Just what the routes read: a JSON body, cookies, query params and headers."""

    def __init__(self, payload=None, cookies=None):
        self._payload = payload or {}
        self.cookies = cookies or {}
        self.query_params = {}
        self.headers = {}

    async def json(self):
        return self._payload


async def _composed_controller(probe_name):
    """The composed ``web`` controller, as a request gets it — the routes call helpers
    contributed by other controllers (website, cart), which a bare class lacks. Composed
    under a throwaway key so the shared cached registry is not mutated."""
    from fullfinity.engine import controller as controller_mod
    from fullfinity.engine.controller import compose_controllers_for_db

    records = await get_model("Module").filter(state="Installed").all()
    installed = {m.identifier for m in records}

    env = env_ctx.get()
    probe = f"{env.db_name}__{probe_name}"
    try:
        composed = compose_controllers_for_db(probe, installed).get("web")
    finally:
        controller_mod._db_controller_registries.pop(probe, None)
        controller_mod._db_route_registries.pop(probe, None)
    return composed()


class _StorefrontCase(TestCase):
    """A storefront, a signed-in shopper, and a controller whose identity we decide."""

    async def setUp(self):
        Website = get_model("Website")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.user = await self.ensure_admin_user()
        await self.user.fetch_related("contact")
        self.contact = self.user.contact
        self.act_as(self.user)

        self.website = await Website.filter().order_by("id ASC").first()
        if self.website is None:
            self.website = (await Website.create(name="Request Trust Site"))[0]
        await self.website.update(
            guest_checkout=True, prices_require_login=False, review_moderation=False
        )

        self.listed = (
            await Product.create(
                name="Trust Listed Mug", sale_price=10.0, track_inventory=False,
                website_published=True, sale_allowed=True,
            )
        )[0]
        self.listed_variant = await ProductVariant.filter(product=self.listed.id).first()

    async def _controller(self, probe, *, contact="signed-in"):
        """The composed controller, acting for `self.contact` or for nobody (None)."""
        ctrl = await _composed_controller(probe)
        shopper = self.contact if contact == "signed-in" else contact
        website = self.website

        async def _signed_in_contact():
            return shopper

        async def _is_signed_in():
            return shopper is not None

        async def _get_website_for_request(_request):
            return website

        # Identity is the one thing the harness cannot produce for real: every user it can
        # act as is signed in. Everything else runs through the real routes.
        ctrl._signed_in_contact = _signed_in_contact
        ctrl._is_signed_in = _is_signed_in
        ctrl._get_website_for_request = _get_website_for_request
        return ctrl

    async def _cart_with_a_line(self, *, contact=None, session_id=None):
        SaleOrder = get_model("SaleOrder")
        cart = await SaleOrder.get_or_create_cart(
            session_id=session_id, contact=contact, website=self.website
        )
        await get_model("SaleOrderLine").create(
            order=cart.id,
            product_variant=self.listed_variant.id,
            description="Trust Listed Mug",
            quantity=1,
            unit_price=10.0,
        )
        return cart

    async def _reload(self, record):
        return await type(record).filter(id=record.id).first()


class TestCheckoutAddressOwnership(_StorefrontCase):
    """M1 — an existing address id must be one of the buyer's own."""

    async def setUp(self):
        await super().setUp()
        Contact = get_model("Contact")
        self.cart = await self._cart_with_a_line(contact=self.contact)
        self.victim = (
            await Contact.create(
                name="Trust Victim", entity_type="Person",
                street="1 Victim Lane", city="Elsewhere", zip="99999",
            )
        )[0]
        self.own = (
            await Contact.create(
                name="Trust Own Address", parent=self.contact.id, entity_type="Address",
                is_shipping=True, is_billing=True, saved=True,
                street="7 Own Street", city="Hometown", zip="11111",
            )
        )[0]

    async def _confirm(self, payload):
        ctrl = await self._controller("addr_ownership")
        return await ctrl.checkout_confirm(_StubRequest(payload))

    async def test_someone_elses_contact_is_refused_as_the_delivery_address(self):
        response = await self._confirm(
            {"shipping_address_id": self.victim.id, "billing_same_as_shipping": True}
        )
        self.assertEqual(response.status_code, 400)
        cart = await self._reload(self.cart)
        self.assertNotEqual(
            cart.delivery_address_id,
            self.victim.id,
            "the order was pointed at another customer's address",
        )

    async def test_someone_elses_contact_is_refused_as_the_invoice_address(self):
        response = await self._confirm(
            {
                "shipping_address_id": self.own.id,
                "billing_same_as_shipping": False,
                "billing_address_id": self.victim.id,
            }
        )
        self.assertEqual(response.status_code, 400)
        cart = await self._reload(self.cart)
        self.assertNotEqual(cart.invoice_address_id, self.victim.id)

    async def test_the_buyers_own_saved_address_is_accepted(self):
        # The response itself depends on the payment set-up of the test database; what this
        # pins is that an OWN address is written, i.e. the check is not "refuse every id".
        await self._confirm({"shipping_address_id": self.own.id, "billing_same_as_shipping": True})
        cart = await self._reload(self.cart)
        self.assertEqual(cart.delivery_address_id, self.own.id)


class TestGuestCheckoutNeverAdoptsAContact(_StorefrontCase):
    """L2 — typing an existing customer's email must not file the order under them."""

    async def setUp(self):
        await super().setUp()
        Contact = get_model("Contact")
        self.existing = (
            await Contact.create(
                name="Trust Repeat Customer", email="trust-repeat@example.com",
                phone="111", entity_type="Person",
            )
        )[0]
        self.session = "trust-guest-session-l2"
        self.cart = await self._cart_with_a_line(session_id=self.session)

    async def test_the_existing_customer_is_left_untouched(self):
        ctrl = await self._controller("guest_adopt", contact=None)
        await ctrl.checkout_confirm(
            _StubRequest(
                {
                    "email": "trust-repeat@example.com",
                    "name": "Somebody Else",
                    "phone": "999",
                    "shipping": {
                        "street": "66 Stranger Street", "city": "Faraway", "zip": "66666",
                        "country": "", "state": "",
                    },
                    "billing_same_as_shipping": True,
                },
                cookies={"cart_session": self.session},
            )
        )

        existing = await self._reload(self.existing)
        self.assertFalse(existing.street, "a stranger's address was written onto the customer")
        self.assertEqual(existing.phone, "111")
        cart = await self._reload(self.cart)
        self.assertNotEqual(
            cart.contact_id, self.existing.id, "the guest order was filed under someone else"
        )
        self.assertEqual(
            (await get_model("Contact").filter(id=cart.contact_id).first()).email,
            "trust-repeat@example.com",
            "the guest's own contact should still carry the email they typed",
        )


class TestCartAddSellsOnlyWhatTheShopLists(_StorefrontCase):
    """M2 — the plain add path."""

    async def _add(self, variant, quantity=1):
        ctrl = await self._controller("cart_add_listed")
        return await ctrl.cart_add(
            _StubRequest({"variant_id": variant.id, "quantity": quantity})
        )

    async def _lines_for(self, variant):
        return await get_model("SaleOrderLine").filter(product_variant=variant.id).count()

    async def _product(self, name, **vals):
        Product = get_model("Product")
        product = (
            await Product.create(name=name, sale_price=10.0, track_inventory=False, **vals)
        )[0]
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def test_an_unpublished_product_is_refused(self):
        variant = await self._product("Trust Unpublished", website_published=False)
        response = await self._add(variant)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(await self._lines_for(variant), 0)

    async def test_a_product_not_for_sale_is_refused(self):
        variant = await self._product(
            "Trust Not For Sale", website_published=True, sale_allowed=False
        )
        response = await self._add(variant)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(await self._lines_for(variant), 0)

    async def test_a_listed_product_is_added(self):
        response = await self._add(self.listed_variant)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(await self._lines_for(self.listed_variant), 1)

    async def test_a_negative_quantity_is_refused(self):
        response = await self._add(self.listed_variant, quantity=-5)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(await self._lines_for(self.listed_variant), 0)


class TestConfiguredAddValidatesTheSelection(_StorefrontCase):
    """M2 — the configurable add path."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")

        colour = (await Attribute.create(name="Trust Colour", default_create_variant="Dynamic"))[0]
        self.red = (await Value.create(attribute=colour, name="Red", price_extra=5.0))[0]
        self.blue = (await Value.create(attribute=colour, name="Blue"))[0]
        gift = (await Attribute.create(name="Trust Gift", default_create_variant="Never"))[0]
        self.gift = (await Value.create(attribute=gift, name="Gift Box", price_extra=-15.0))[0]
        self.foreign = (await Value.create(attribute=gift, name="Not Offered", price_extra=-500.0))[0]

        self.product = (
            await Product.create(
                name="Trust Configurable", track_inventory=False, sale_price=20.0,
                sale_allowed=True, has_variants=True, website_published=True,
            )
        )[0]
        await Line.create(
            product=self.product, attribute=colour,
            value_ids=[["link", self.red.id], ["link", self.blue.id]],
        )
        # The gift line offers ONE of the attribute's two values.
        await Line.create(product=self.product, attribute=gift, value_ids=[["link", self.gift.id]])
        self.product = await Product.filter(id=self.product.id).first()

        # An all-Always product: every combination exists up front.
        size = (await Attribute.create(name="Trust Size", default_create_variant="Always"))[0]
        self.small = (await Value.create(attribute=size, name="S"))[0]
        self.large = (await Value.create(attribute=size, name="L"))[0]
        self.always = (
            await Product.create(
                name="Trust Always", track_inventory=False, sale_price=20.0,
                sale_allowed=True, has_variants=True, website_published=True,
            )
        )[0]
        await Line.create(
            product=self.always, attribute=size,
            value_ids=[["link", self.small.id], ["link", self.large.id]],
        )
        self.always = await Product.filter(id=self.always.id).first()

    async def _resolve(self, product, value_ids):
        ctrl = await self._controller("configured_add")
        return await ctrl._resolve_configured_variant(product.id, value_ids, None)

    async def test_a_value_the_product_does_not_offer_is_refused(self):
        data, err = await self._resolve(self.product, [self.red.id, self.foreign.id])
        self.assertIsNone(data)
        self.assertIsNotNone(err, "a value from outside the product's lines was accepted")

    async def test_a_repeated_value_is_refused(self):
        """Repeating a value multiplied its surcharge — a negative one drove the price down."""
        data, err = await self._resolve(self.product, [self.red.id, self.gift.id, self.gift.id])
        self.assertIsNone(data)
        self.assertIsNotNone(err)

    async def test_two_values_for_one_attribute_are_refused(self):
        data, err = await self._resolve(self.product, [self.red.id, self.blue.id, self.gift.id])
        self.assertIsNone(data)
        self.assertIsNotNone(err)

    async def test_an_unpublished_product_is_refused(self):
        await self.product.update(website_published=False)
        data, err = await self._resolve(self.product, [self.red.id, self.gift.id])
        self.assertIsNone(data)
        self.assertIsNotNone(err)

    async def test_an_archived_always_combination_is_not_revived(self):
        """Always-mode rows are generated up front, so a missing/archived one was taken out
        by the merchant — a shopper's request must not bring it back."""
        ProductVariant = get_model("ProductVariant")
        variants = await ProductVariant.filter(product=self.always.id).prefetch_related(
            "attribute_values"
        ).all()
        large = next(
            v for v in variants if {av.id for av in v.attribute_values} == {self.large.id}
        )
        await large.update(active=False)

        data, err = await self._resolve(self.always, [self.large.id])
        self.assertIsNone(data)
        self.assertIsNotNone(err)
        large = await ProductVariant.filter(id=large.id).include_archived().first()
        self.assertFalse(large.active, "the archived variant was reactivated by a shopper")

    async def test_a_dynamic_combination_is_still_created_on_demand(self):
        """The mode exists for exactly this — the guard must not close it."""
        data, err = await self._resolve(self.product, [self.blue.id, self.gift.id])
        self.assertIsNone(err)
        self.assertIsNotNone(data["variant"].id)


class TestWishlistMoveToCart(_StorefrontCase):
    """L1 + M2 — move-to-cart works on the caller's own list, by the cart's rules."""

    async def _item_for(self, contact, variant):
        Wishlist = get_model("Wishlist")
        wishlist = await Wishlist.get_or_create(contact=contact, website=self.website)
        return (
            await get_model("WishlistItem").create(
                wishlist=wishlist.id, product_variant=variant.id
            )
        )[0]

    async def _move(self, item):
        ctrl = await self._controller("wishlist_move")
        return await ctrl.wishlist_move_to_cart(_StubRequest({"item_id": item.id}))

    async def test_another_shoppers_item_cannot_be_moved(self):
        other = (
            await get_model("Contact").create(name="Trust Other Shopper", entity_type="Person")
        )[0]
        item = await self._item_for(other, self.listed_variant)

        response = await self._move(item)
        self.assertEqual(response.status_code, 404)
        self.assertTrue(
            await get_model("WishlistItem").filter(id=item.id).exists(),
            "another shopper's wishlist entry was deleted",
        )

    async def test_an_unpublished_product_is_not_moved_into_the_cart(self):
        await self.listed.update(website_published=False)
        item = await self._item_for(self.contact, self.listed_variant)

        response = await self._move(item)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            await get_model("SaleOrderLine").filter(product_variant=self.listed_variant.id).count(),
            0,
        )
        self.assertTrue(await get_model("WishlistItem").filter(id=item.id).exists())

    async def test_an_own_listed_item_is_moved(self):
        item = await self._item_for(self.contact, self.listed_variant)
        response = await self._move(item)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(await get_model("WishlistItem").filter(id=item.id).exists())


class TestReviewRules(_StorefrontCase):
    """L5 + L6 — who may review what, how often, and who may vote."""

    async def _submit(self, product):
        ctrl = await self._controller("review_rules")
        return await ctrl.review_submit(
            _StubRequest({"product_id": product.id, "rating": 5, "body": "Lovely."})
        )

    async def _reviews_of(self, product):
        return await get_model("ProductReview").filter(product=product.id).count()

    async def test_an_unpublished_product_cannot_be_reviewed(self):
        hidden = (await get_model("Product").create(name="Trust Hidden", website_published=False))[0]
        response = await self._submit(hidden)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(await self._reviews_of(hidden), 0)

    async def test_a_customer_reviews_a_product_once(self):
        await self._submit(self.listed)
        response = await self._submit(self.listed)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(await self._reviews_of(self.listed), 1)

    async def test_a_rejected_review_does_not_hold_the_slot(self):
        await self._submit(self.listed)
        review = await get_model("ProductReview").filter(product=self.listed.id).first()
        # Published reviews are frozen except for moderation fields — state is one of them.
        await review.update(state="Rejected")

        response = await self._submit(self.listed)
        self.assertEqual(response.status_code, 200)

    async def test_an_anonymous_helpful_vote_is_refused(self):
        review = (
            await get_model("ProductReview").create(
                product=self.listed.id, author_name="Someone", rating=4,
                body="Fine.", state="Published",
            )
        )[0]
        ctrl = await self._controller("helpful_anon", contact=None)

        for _ in range(3):
            response = await ctrl.review_helpful(_StubRequest(), review.id)
            self.assertEqual(response.status_code, 401)

        review = await get_model("ProductReview").filter(id=review.id).first()
        self.assertEqual(review.helpful_count, 0, "anonymous clicks were counted")


class TestCartUpdateAnswersAsAddDoes(_StorefrontCase):
    """Changing a cart line's quantity is judged by the same rules as adding it.

    `/shop/api/cart/update` wrote the body's quantity straight onto the line: add one of a
    stock-limited product and update it to 10,000, keep a line whose product was
    unpublished since, or crash the route with a non-numeric quantity.
    """

    async def _update(self, cart, quantity):
        await cart.fetch_related("lines")
        line = cart.lines[0]
        ctrl = await self._controller("cart_update")
        response = await ctrl.cart_update(_StubRequest({"line_id": line.id, "quantity": quantity}))
        return response, await get_model("SaleOrderLine").filter(id=line.id).first()

    async def test_a_listed_product_is_updated(self):
        cart = await self._cart_with_a_line(contact=self.contact)
        response, line = await self._update(cart, 3)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(float(line.quantity), 3.0)

    async def test_a_product_unpublished_since_cannot_be_increased(self):
        cart = await self._cart_with_a_line(contact=self.contact)
        await self.listed.update(website_published=False)
        response, line = await self._update(cart, 50)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(float(line.quantity), 1.0, "the unpublished product's line was grown")

    async def test_a_non_numeric_quantity_is_refused_not_a_crash(self):
        cart = await self._cart_with_a_line(contact=self.contact)
        for bad in ("lots", None, True, "nan", "inf"):
            response, line = await self._update(cart, bad)
            self.assertEqual(response.status_code, 400, f"{bad!r} was not refused")
            self.assertEqual(float(line.quantity), 1.0)

    async def test_the_shops_availability_rule_applies(self):
        from unittest.mock import patch

        cart = await self._cart_with_a_line(contact=self.contact)
        Variant = type(self.listed_variant)

        async def only_two(_self, requested_qty):
            return "Only 2 left in stock." if requested_qty > 2 else None

        with patch.object(Variant, "check_cart_availability", only_two):
            response, line = await self._update(cart, 10_000)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(float(line.quantity), 1.0, "update went past the stock the add enforces")

    async def test_zero_removes_the_line(self):
        cart = await self._cart_with_a_line(contact=self.contact)
        response, line = await self._update(cart, 0)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(line)


class TestWishlistShowsOnlyWhatTheShopSells(_StorefrontCase):
    """A wishlist renders name, image and price, so it holds only what the catalogue lists.

    `/shop/api/wishlist/add` accepted any variant id, and the wishlist page and API then
    rendered it — walking ids listed unpublished and internal products.
    """

    async def _add(self, variant_id):
        ctrl = await self._controller("wishlist_add")
        return await ctrl.wishlist_add(_StubRequest({"variant_id": variant_id}))

    async def _listed_ids(self):
        ctrl = await self._controller("wishlist_get")
        response = await ctrl.wishlist_get(_StubRequest())
        import json

        return [i["variant_id"] for i in json.loads(response.body)["items"]]

    async def test_a_listed_product_is_saved(self):
        response = await self._add(self.listed_variant.id)
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.listed_variant.id, await self._listed_ids())

    async def test_an_unpublished_product_is_refused(self):
        hidden = (
            await get_model("Product").create(
                name="Internal Prototype", sale_price=99.0, track_inventory=False,
                website_published=False, sale_allowed=True,
            )
        )[0]
        variant = await get_model("ProductVariant").filter(product=hidden.id).first()
        response = await self._add(variant.id)
        self.assertEqual(response.status_code, 409)
        self.assertNotIn(variant.id, await self._listed_ids())

    async def test_a_product_unpublished_after_saving_is_no_longer_shown(self):
        await self._add(self.listed_variant.id)
        await self.listed.update(website_published=False)
        self.assertNotIn(
            self.listed_variant.id, await self._listed_ids(),
            "the wishlist kept rendering a product the shop stopped listing",
        )
