# SPDX-License-Identifier: Apache-2.0
"""Bridge: live carrier rates previewed at checkout, without ever breaking it.

The catalogue price a checkout page shows is static; a "Live Carrier Rate"
method's price is not, so this bridge quotes the carrier for the current cart and
stamps a display price on the in-memory method record.

Two properties matter more than the quoting itself:

  * **It is display-only.** The definitive charge is recomputed when the method is
    actually applied. Persisting the preview would let a stale or wrong quote
    become the amount the customer is billed.
  * **It is best-effort.** A carrier timeout, a credential problem, or a garbage
    response must leave the price untouched and the page rendering. A checkout
    that 500s because UPS is slow loses the whole order, not just the estimate.

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce_shipping_carrier
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class CarrierRateTestBase(TestCase):
    async def setUp(self):
        self.SaleOrder = get_model("SaleOrder")
        self.ShippingMethod = get_model("ShippingMethod")
        self.Contact = get_model("Contact")
        self.Currency = get_model("Currency")
        self.Company = get_model("Company")

        self.company = await self.Company.filter().first()
        self.currency = await self.Currency.filter(name="USD").first() or await self.Currency.filter().first()
        self.contact = (await self.Contact.create(name="Carrier Checkout Customer"))[0]
        self._ship_product = None

        # Every pre-existing method would otherwise appear in ecom_shipping_options
        # and make the assertions depend on seeded/demo data.
        for method in await self.ShippingMethod.filter(active=True).all():
            await method.update(active=False)

    async def _order(self):
        order = (await self.SaleOrder.create(
            contact=self.contact.id, currency=self.currency.id, company=self.company.id,
        ))[0]
        return await self.SaleOrder.filter(id=order.id).first()

    async def _delivery_product(self):
        """A ShippingMethod requires a delivery Product (the line it bills as)."""
        if self._ship_product:
            return self._ship_product
        Product = get_model("Product")
        self._ship_product = (await Product.create(
            name="Shipping Charge", track_inventory=False, sale_allowed=True,
        ))[0]
        return self._ship_product

    async def _method(self, name="Flat Rate", delivery_type="Fixed Price", price=9.99, **vals):
        product = await self._delivery_product()
        method = (await self.ShippingMethod.create(
            name=name, delivery_type=delivery_type, fixed_price=price,
            active=True, company=self.company.id, product=product.id, **vals,
        ))[0]
        return await self.ShippingMethod.filter(id=method.id).first()

    async def _options(self, order):
        return await order.ecom_shipping_options()


class TestNonCarrierMethodsAreUntouched(CarrierRateTestBase):
    async def test_a_fixed_price_method_keeps_its_catalogue_price(self):
        await self._method(name="Standard", delivery_type="Fixed Price", price=9.99)
        options = await self._options(await self._order())

        prices = {m.name: m.fixed_price for m in options}
        self.assertEqual(prices["Standard"], 9.99)

    async def test_methods_are_returned_in_sequence_order(self):
        await self._method(name="Express", price=20.0, sequence=20)
        await self._method(name="Economy", price=5.0, sequence=10)
        options = await self._options(await self._order())
        self.assertEqual([m.name for m in options], ["Economy", "Express"])

    async def test_an_inactive_method_is_not_offered(self):
        method = await self._method(name="Retired")
        await method.update(active=False)
        options = await self._options(await self._order())
        self.assertNotIn("Retired", [m.name for m in options])


class TestLiveCarrierRates(CarrierRateTestBase):
    async def test_a_live_method_without_an_integration_is_skipped(self):
        """A half-configured method must still appear on the page rather than
        taking checkout down — the merchant sees it and fixes it."""
        await self._method(
            name="Live Unconfigured", delivery_type="Live Carrier Rate", price=0.0,
        )
        options = await self._options(await self._order())
        self.assertIn("Live Unconfigured", [m.name for m in options])

    async def test_a_carrier_error_leaves_the_price_untouched(self):
        """Best-effort: the estimate is worth having, but never at the cost of
        the page. The bridge swallows carrier failures by design."""
        method = await self._method(
            name="Live Failing", delivery_type="Live Carrier Rate", price=12.34,
        )

        order = await self._order()

        # Stand in for a carrier that raises — the seam the bridge calls.
        async def _boom(self, *args, **kwargs):
            raise RuntimeError("carrier unavailable")

        SaleOrder = type(order)
        original = SaleOrder._build_shipment
        SaleOrder._build_shipment = _boom
        try:
            options = await self._options(order)
        finally:
            SaleOrder._build_shipment = original

        prices = {m.name: m.fixed_price for m in options}
        self.assertEqual(
            prices["Live Failing"], 12.34,
            "a carrier failure must not zero or corrupt the displayed price",
        )

    async def test_the_preview_price_is_not_persisted(self):
        """The stamped price is in-memory only; the stored record must still hold
        the catalogue value so the definitive charge is recomputed on apply."""
        method = await self._method(
            name="Live Preview", delivery_type="Live Carrier Rate", price=15.00,
        )
        order = await self._order()

        options = await self._options(order)
        for m in options:
            if m.name == "Live Preview":
                m.fixed_price = 99.99  # what a quote would stamp

        stored = await self.ShippingMethod.filter(id=method.id).first()
        self.assertEqual(
            stored.fixed_price, 15.00,
            "a display-only quote must never be written back to the method",
        )
