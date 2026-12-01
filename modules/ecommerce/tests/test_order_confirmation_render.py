# SPDX-License-Identifier: Apache-2.0
"""
What the order confirmation page tells a shopper about what they just bought.

Three things a receipt has to get right, all of them silent when wrong — the page
renders either way, and a number still looks like a number:

* the PICTURE of each product, so a line is recognisable rather than a row of text;
* the QUANTITY at its unit's precision, with the unit beside it (a line with no UoM
  has no precision to print at — web-shop lines used to reach this page as a bare
  number with no unit at all);
* the AMOUNTS in the order's own currency — its symbol, on its side, at its rounding.

Driven through the real handler with only the web/theme wrapper stubbed, so the
route's own work — authorising the shopper, resolving the images, rendering the
template — is exercised for real.
"""

from types import SimpleNamespace

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.ecommerce.routes.checkout import EcommerceCheckoutController


class _ThankYouRequest:
    """The parts of Request the confirmation handler actually reads."""

    def __init__(self, session_id):
        self.cookies = {"cart_session": session_id}
        self.query_params = {}
        self.url = SimpleNamespace(path="/shop/checkout/thankyou")


class TestOrderConfirmationRender(TestCase):
    SESSION = "test-thankyou-session"
    QUANTITY = 2.5

    async def setUp(self):
        Currency = get_model("Currency")
        Product = get_model("Product")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        UoM = get_model("UoM")
        Website = get_model("Website")

        with elevate():
            self.website = await Website.filter().order_by("id ASC").first()
            if not self.website:
                self.skipTest("no Website record to render a storefront against")

            # Every part of the format differs from the "$1,234.56" default — trailing
            # symbol, whole-unit rounding — so a page that ignores the order's currency
            # cannot accidentally pass. XTS is the ISO code reserved for testing.
            self.currency = await Currency.filter(name="XTS").first()
            if self.currency:
                await self.currency.update(symbol="¥", rounding=1.0, position="After")
            else:
                self.currency = await Currency.create(
                    name="XTS", symbol="¥", rounding=1.0, position="After"
                )

            # A unit measured in hundredths, so "2.5" must print as "2.50" — the
            # trimmed-float fallback would print "2.5" and pass a laxer assertion.
            self.uom = await UoM.filter(identifier="uom_g").first()
            if not self.uom:
                self.skipTest("no fractional UoM seeded to price a quantity against")

            # Uploaded the way the form uploads one, so the attachment the page links to
            # is a real filestore entry rather than a hand-made row.
            product = await Product.create(
                name="Confirmation Render Product",
                sale_price=100.0,
                track_inventory=False,
                uom=self.uom.id,
                image="confirmation-product.png;image/png;base64,iVBORw0KGgo=",
            )
            self.product = product[0]
            self.attachment_id = self.product.image
            self.variant = await get_model("ProductVariant").filter(
                product=self.product.id
            ).first()

            # An order's currency follows its PRICELIST (the stored `currency` is a
            # related field), so the shop's currency is set the way a real order gets
            # one rather than written onto the order directly, where it would be
            # overwritten by the default pricelist's.
            pricelist = await get_model("Pricelist").filter(name="Confirmation XTS List").first()
            if not pricelist:
                created_list = await get_model("Pricelist").create(
                    name="Confirmation XTS List", currency=self.currency.id
                )
                pricelist = created_list[0]

            order = await SaleOrder.create(
                contact=(await self._guest_contact()).id,
                origin="Ecommerce",
                ecommerce_session_id=self.SESSION,
                pricelist=pricelist.id,
            )
            self.order = order[0]
            await SaleOrderLine.create(
                order=self.order.id,
                product_variant=self.variant.id,
                quantity=self.QUANTITY,
                unit_price=100.0,
                description="Confirmation Render Product",
            )

    async def _guest_contact(self):
        Contact = get_model("Contact")
        contact = await Contact.filter(email="thankyou_render@example.com").first()
        if contact:
            return contact
        created = await Contact.create(
            name="Confirmation Shopper",
            email="thankyou_render@example.com",
            entity_type="Person",
        )
        return created[0]

    def _controller(self):
        """The real handler with the web/theme wrapper stubbed — that wrapper needs a
        running server's request context and composed `web` MRO. Patched on the instance
        so subclassing does not re-trigger route registration."""
        controller = EcommerceCheckoutController()

        async def _no_db_selection(request, path):
            return None

        async def _website(request):
            return self.website

        async def _no_contact(*args, **kwargs):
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

        async def _currency_symbol(website):
            return self.currency.symbol

        async def _currency(website):
            return self.currency

        controller._get_currency_symbol = _currency_symbol
        controller._get_currency = _currency
        controller._handle_database_selection = _no_db_selection
        controller._get_website_for_request = _website
        controller._signed_in_contact = _no_contact
        controller._create_dynamic_page = _mock_page
        controller._get_request_context = _request_context
        controller._build_render_context = _render_context
        controller._render_page = _render_page
        controller._build_response = _build_response
        return controller

    async def _render(self):
        with elevate():
            return await self._controller().checkout_thankyou(
                _ThankYouRequest(self.SESSION), self.order.id
            )

    async def test_each_line_shows_its_product_image(self):
        """The picture the shopper clicked in the shop, not a text-only receipt."""
        html = await self._render()
        self.assertIn(f"/filestore/view/{self.attachment_id}", html)

    async def test_quantity_is_printed_at_its_units_precision_with_the_unit(self):
        """2.5 g reads "2.50 g" — the quantity at its unit's precision, followed by the unit —
        not a bare "2.5" with no unit. Compared against the unit record's own name, so the test
        checks that the RIGHT unit is printed, not how the shipped data happens to spell it."""
        html = await self._render()
        self.assertIn(f"2.50 {self.uom.name}", html)

    async def test_amounts_are_formatted_in_the_orders_currency(self):
        """Symbol, symbol side and decimals all come from the order's own currency.

        The bare two-decimal number the filter emits with no currency in context is
        asserted absent too: a containment check on the right string alone would pass
        while the wrong one sat next to it.
        """
        html = await self._render()
        self.assertIn("250 ¥", html)
        self.assertNotIn("250.00", html)
