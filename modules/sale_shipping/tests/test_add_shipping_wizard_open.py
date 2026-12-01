# SPDX-License-Identifier: Apache-2.0
"""Guard: the Add Shipping wizard's OPEN path.

`_get_wizard_metadata` materializes a wizard via `new(init_mode=True)` and serializes the
instance, so a relational default must be an id or a record — a hand-built
`{"id": ..., "symbol": ...}` dict is rejected by the ManyToOne setter and the wizard fails
to open outright. This wizard used to build exactly such a dict for `currency`, and nothing
opened it in tests. This drives the real open path against a real order so the `currency`
branch executes.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.api.api import _get_wizard_metadata
from fullfinity.engine.testing import TestCase


class TestAddShippingWizardOpen(TestCase):
    async def _order(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")
        Product = get_model("Product")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Shipping Wizard PL", currency=currency)

        contact = await Contact.create(name="Add Shipping Wizard Customer")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)

        product = await Product.create(name="Wizard Widget", track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test Line",
            product_variant=variant.id,
            quantity=1,
            unit_price=100.0,
        )
        return order

    async def test_wizard_opens_with_hydrated_currency(self):
        order = await self._order()

        # Must not raise — the regression was a dict assigned to the currency M2O, which
        # made new() throw so the wizard never opened.
        meta = await _get_wizard_metadata("AddShippingWizard", {"default_order": order.id})
        defaults = meta["defaults"]

        order_val = defaults.get("order")
        order_id = order_val.get("id") if isinstance(order_val, dict) else order_val
        self.assertEqual(order_id, order.id)

        currency = defaults.get("currency")
        if currency is not None:
            self.assertIsInstance(
                currency,
                dict,
                f"currency must hydrate to an object the widget can render, got {currency!r}",
            )

    async def test_wizard_open_serves_a_composed_view(self):
        order = await self._order()
        meta = await _get_wizard_metadata("AddShippingWizard", {"default_order": order.id})
        self.assertIsNotNone(meta.get("view"), "wizard must return a view")
        self.assertTrue(meta["view"]["arch"], "composed wizard arch must be non-empty")
