# SPDX-License-Identifier: Apache-2.0
"""
How a saved product PRICES on the wishlist page.

The wishlist card is the only storefront surface that priced a product outside the
catalog's own code path, and it got both halves of "what does this cost" wrong: it
printed the amount with no currency at all (the `|money` filter falls back to a bare
two-decimal number when the render context carries no `currency`, so a shop selling
in yen showed `1234.00`), and it read the PRODUCT's base price rather than the
variant's, so a saved "XL / Red" was quoted as if it were the plain one.

Both are silent — the page renders, the number looks like a number — so they are
pinned here rather than left to be noticed on a live shop.
"""

from types import SimpleNamespace

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.ecommerce.routes.wishlist_api import EcommerceWishlistController


class _WishlistRequest:
    """The parts of Request the wishlist page handler actually reads."""

    def __init__(self, session_id):
        self.cookies = {"cart_session": session_id}
        self.query_params = {}
        self.url = SimpleNamespace(path="/shop/wishlist")


class TestWishlistRender(TestCase):
    SESSION = "test-wishlist-session"
    BASE_PRICE = 1200.0
    SURCHARGE = 34.0

    async def setUp(self):
        Currency = get_model("Currency")
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        TemplateLine = get_model("ProductTemplateAttributeLine")
        Website = get_model("Website")

        with elevate():
            self.website = await Website.filter().order_by("id ASC").first()
            if not self.website:
                self.skipTest("no Website record to render a storefront against")

            # A currency whose rounding is a whole unit and whose symbol trails the amount:
            # every part of the format differs from the "$1,234.56" default, so a card that
            # ignores the shop's currency cannot accidentally pass. XTS is the ISO code
            # reserved for testing, so it names nothing a database would really trade in.
            self.currency = await Currency.filter(name="XTS").first()
            if self.currency:
                await self.currency.update(symbol="¥", rounding=1.0, position="After")
            else:
                self.currency = await Currency.create(
                    name="XTS", symbol="¥", rounding=1.0, position="After"
                )
            await self.website.update(shop_currency=self.currency.id)

            size = await ProductAttribute.create(name="Wishlist Size", default_create_variant="Always")
            xl = await ProductAttributeValue.create(
                attribute=size, name="XL", price_extra=self.SURCHARGE
            )
            product = await Product.create(
                name="Wishlist Render Product",
                sale_price=self.BASE_PRICE,
                track_inventory=False,
                has_variants=True,
                # A wishlist holds only what the shop lists (it withholds the rest).
                website_published=True,
                sale_allowed=True,
            )
            self.product = product[0]
            await TemplateLine.create(
                product=self.product.id, attribute=size.id, value_ids=[["link", xl.id]]
            )

            self.variant, _, _ = await self.product.get_or_create_variant([xl])

            # Keyed on the same (session, website) pair the page handler resolves.
            wishlist = await get_model("Wishlist").get_or_create(
                session_id=self.SESSION, website=self.website
            )
            await get_model("WishlistItem").create(
                wishlist=wishlist.id, product_variant=self.variant.id
            )

    def _controller(self):
        """The real page handler, reduced to the wishlist content block: everything the
        web/theme wrapper contributes is stubbed (it needs a full web request context and
        the composed `web` MRO, which only exists in a running server), leaving the
        handler's own work — resolving the shopper, pricing the saved items, and rendering
        the card template — exercised for real. Patched on the instance so subclassing does
        not re-trigger route registration.
        """
        controller = EcommerceWishlistController()

        async def _no_db_selection(request, path):
            return None

        async def _website(request):
            return self.website

        async def _guest(*args, **kwargs):
            return None

        def _mock_page(**kwargs):
            return SimpleNamespace(**kwargs)

        async def _request_context(request, path):
            return {}

        async def _render_context(page, blocks, request_context):
            return {}

        async def _render_page(page, rendered_blocks, render_context):
            return "\n".join(rendered_blocks)

        async def _build_response(request, html, request_context):
            return html

        controller._handle_database_selection = _no_db_selection
        controller._get_website_for_request = _website
        controller._signed_in_contact = _guest
        controller._create_dynamic_page = _mock_page
        controller._get_request_context = _request_context
        controller._build_render_context = _render_context
        controller._render_page = _render_page
        controller._build_response = _build_response
        return controller

    async def _render(self):
        with elevate():
            return await self._controller().wishlist_page(_WishlistRequest(self.SESSION))

    async def test_price_carries_the_shop_currency(self):
        """Symbol, symbol side and decimals all come from the shop's currency.

        The bare two-decimal number the filter emits with no currency in context is what
        shipped, so it is asserted absent as well — a containment check on the right
        string alone would still pass if the wrong one were printed beside it.
        """
        html = await self._render()

        self.assertIn("1,234 ¥", html)
        self.assertNotIn("1234.00", html)
        self.assertNotIn("1,234.00", html)

    async def test_price_is_the_variants_own_list_price(self):
        """Attribute surcharges belong in the figure — the card must not quote the
        product's base price for a variant that costs more than it."""
        html = await self._render()

        self.assertIn(f"{self.BASE_PRICE + self.SURCHARGE:,.0f} ¥", html)
        self.assertNotIn(f"{self.BASE_PRICE:,.0f} ¥", html)

    async def test_card_opens_the_saved_products_page(self):
        """The image and the name both lead to the product, as on every other storefront
        card — the card used to offer only Add to Cart and Remove, with no way back to the
        product a shopper had saved."""
        with elevate():
            await self.product.update(website_slug="wishlist-render-product")
        html = await self._render()

        self.assertIn('class="product-card-link" href="/shop/product/wishlist-render-product"', html)
        self.assertIn('<a href="/shop/product/wishlist-render-product">', html)
