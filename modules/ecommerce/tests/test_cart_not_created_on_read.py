# SPDX-License-Identifier: Apache-2.0
"""A cart is born when a shopper adds something — never when they LOOK.

The bug class these pin: the storefront's header mini-cart fires `/shop/api/cart` and
`/shop/api/cart/count` on every page, and the cart page and checkout page resolve a cart
to render. All of them went through `get_or_create_cart`, so merely loading a shop page
INSERTED a `SaleOrder` — an empty quotation per visitor, crawlers included, landing in the
sales team's quotation list with a pricelist, a currency and a salesperson on it.

The second half is who that cart belonged to. A guest cart is identified by the browser
session alone (the "Website Visitor" contact is shared by everybody), and a first-ever
request carries no session cookie — so the lookup fell back to the shared contact and
handed the visitor whichever guest cart already existed, someone else's items included.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


def _request(path="/shop/api/cart", cookies=None):
    """A real Request, built from a scope — cookies are parsed from the header."""
    from starlette.requests import Request

    headers = [(b"host", b"testserver")]
    if cookies:
        raw = "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()
        headers.append((b"cookie", raw))
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": headers,
            "client": ("127.0.0.1", 0),
            "server": ("testserver", 80),
        }
    )


class TestCartNotCreatedOnRead(TestCase):
    """The model seam: `resolve_cart` looks, `get_or_create_cart` writes."""

    async def setUp(self):
        self.SaleOrder = get_model("SaleOrder")
        Contact = get_model("Contact")
        self.customer = await Contact.create(
            name="Read Path Customer",
            email="read_path_customer@example.com",
            entity_type="Person",
        )
        self.customer = self.customer[0]

    async def _cart_count(self):
        return len(
            await self.SaleOrder.filter(origin="Ecommerce", is_cart=True).all()
        )

    async def test_resolve_cart_without_create_makes_nothing(self):
        """The read path answers None and leaves the database alone."""
        before = await self._cart_count()

        cart = await self.SaleOrder.resolve_cart(session_id="read-only-sess-001")

        self.assertIsNone(cart, "A read resolved a cart into existence.")
        self.assertEqual(
            before,
            await self._cart_count(),
            "Looking at an empty cart created an order.",
        )

    async def test_resolve_cart_with_create_starts_one_carrying_its_session(self):
        """The write path creates, and the new cart is findable by the same session.

        The session has to be ON the cart: it used to be minted for the cookie only, so
        the next request found nothing and started a second cart, while the session-less
        one stayed matchable by every other cookie-less visitor.
        """
        cart = await self.SaleOrder.resolve_cart(session_id="write-sess-001", create=True)

        self.assertIsNotNone(cart)
        self.assertEqual(cart.ecommerce_session_id, "write-sess-001")
        found = await self.SaleOrder.find_open_cart("write-sess-001", None)
        self.assertIsNotNone(found)
        self.assertEqual(found.id, cart.id)

    async def test_a_sessionless_guest_never_adopts_another_visitors_cart(self):
        """The shared placeholder contact is not an identity — it is everybody."""
        theirs = await self.SaleOrder.resolve_cart(session_id="other-visitor-sess", create=True)

        mine = await self.SaleOrder.resolve_cart(create=True)

        self.assertIsNotNone(mine)
        self.assertNotEqual(
            mine.id,
            theirs.id,
            "A visitor with no session cookie was handed another visitor's cart.",
        )

    async def test_reading_still_folds_a_guest_cart_into_the_account(self):
        """Signing in must not have to wait for the next write to show the basket.

        The merge used to ride along with cart creation, which every read performed. Now
        that reads do not create, the read path has to keep merging on its own — or a
        shopper who signs in sees an empty cart until they add something else.
        """
        guest = await self.SaleOrder.resolve_cart(session_id="merge-on-read-sess", create=True)

        resolved = await self.SaleOrder.resolve_cart(
            session_id="merge-on-read-sess", contact=self.customer
        )

        self.assertIsNotNone(resolved, "The guest cart was not folded in on a read.")
        self.assertEqual(resolved.id, guest.id)
        self.assertEqual(resolved.contact_id, self.customer.id)


class TestCartReadRoutesCreateNothing(TestCase):
    """The routes the header fires on EVERY storefront page."""

    def _controller(self):
        # The COMPOSED "web" controller, not the module's own class: these routes are
        # contributed to the shared storefront controller via `__inherit__`, and the
        # website resolution / sign-in helpers they call live on other contributors.
        from fullfinity.engine.controller import compose_controllers, get_controller
        from fullfinity.engine.module_registry import get_module_load_order

        composed = get_controller("web")
        if composed is None:
            # Composition happens at server start, which a test process never runs.
            compose_controllers(get_module_load_order())
            composed = get_controller("web")
        self.assertIsNotNone(
            composed, "No composed 'web' controller — the storefront routes cannot run."
        )
        return composed()

    async def _cart_count(self):
        SaleOrder = get_model("SaleOrder")
        return len(await SaleOrder.filter(origin="Ecommerce", is_cart=True).all())

    async def test_cart_get_on_a_fresh_visitor_creates_no_order(self):
        import json

        controller = self._controller()
        before = await self._cart_count()

        response = await controller.cart_get(_request(cookies={"cart_session": "fresh-visitor-1"}))

        self.assertEqual(
            before,
            await self._cart_count(),
            "GET /shop/api/cart created a quotation for a visitor who has bought nothing.",
        )
        payload = json.loads(bytes(response.body))
        self.assertEqual(payload["item_count"], 0)
        self.assertEqual(payload["lines"], [])
        self.assertEqual(payload["total"], 0.0)

    async def test_cart_count_on_a_fresh_visitor_creates_no_order(self):
        import json

        controller = self._controller()
        before = await self._cart_count()

        response = await controller.cart_count(_request(cookies={"cart_session": "fresh-visitor-2"}))

        self.assertEqual(
            before,
            await self._cart_count(),
            "The header badge created a quotation just by rendering.",
        )
        self.assertEqual(json.loads(bytes(response.body))["count"], 0)

    async def test_cart_get_issues_a_session_before_there_is_a_cart(self):
        """The cookie has to exist first: it is the only thing a guest cart is keyed by."""
        response = await self._controller().cart_get(_request())

        set_cookies = [
            value.decode()
            for key, value in response.raw_headers
            if key.decode().lower() == "set-cookie"
        ]
        self.assertTrue(
            any("cart_session=" in c for c in set_cookies),
            "A first-time visitor was not issued a cart session, so their first "
            "add-to-cart has no identity to key a guest cart by.",
        )
