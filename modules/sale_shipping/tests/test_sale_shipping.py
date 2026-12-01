# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestApplyShippingMethod(TestCase):
    """Applying a shipping method to a sales order creates a priced shipping line
    and links the method — the logic shared by the wizard and the online store."""

    async def _shipping_product(self):
        Product = get_model("Product")
        return await Product.create(
            name="Delivery Service",
            track_inventory=False,
            sale_allowed=True,
        )

    async def _order_with_lines(self, lines_data):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)

        contact = await Contact.create(name="Shipping Test Customer")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)
        for line_data in lines_data:
            line_data.setdefault("description", "Test Line")
            await SaleOrderLine.create(order=order.id, display_type="Product", **line_data)
        return order

    async def _create_storable_variant(self, name="Widget", weight=0.0):
        Product = get_model("Product")
        product = await Product.create(name=name, track_inventory=True, weight=weight)
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def test_apply_fixed_price_creates_shipping_line(self):
        """apply_shipping_method adds a single shipping line and sets shipping_method."""
        ShippingMethod = get_model("ShippingMethod")
        product = await self._shipping_product()
        method = await ShippingMethod.create(
            name="Flat Rate", product=product.id,
            delivery_type="Fixed Price", fixed_price=9.99,
        )
        variant = await self._create_storable_variant("Shipped Widget")
        order = await self._order_with_lines(
            [{"product_variant": variant.id, "quantity": 1, "unit_price": 100.0}]
        )

        price = await order.apply_shipping_method(method)
        self.assertAlmostEqual(price, 9.99, places=2)

        await order.fetch_related("lines", "shipping_method")
        shipping_lines = [l for l in order.lines if l.is_shipping_line]
        self.assertEqual(len(shipping_lines), 1)
        self.assertAlmostEqual(shipping_lines[0].unit_price, 9.99, places=2)
        self.assertEqual(order.shipping_method.id, method.id)

    async def test_reapplying_replaces_shipping_line(self):
        """Applying a second method replaces the shipping line (never stacks)."""
        ShippingMethod = get_model("ShippingMethod")
        product = await self._shipping_product()
        m1 = await ShippingMethod.create(
            name="Standard", product=product.id, delivery_type="Fixed Price", fixed_price=5.0,
        )
        m2 = await ShippingMethod.create(
            name="Express", product=product.id, delivery_type="Fixed Price", fixed_price=20.0,
        )
        variant = await self._create_storable_variant("Rewrapped Widget")
        order = await self._order_with_lines(
            [{"product_variant": variant.id, "quantity": 1, "unit_price": 50.0}]
        )

        await order.apply_shipping_method(m1)
        await order.apply_shipping_method(m2)

        await order.fetch_related("lines", "shipping_method")
        shipping_lines = [l for l in order.lines if l.is_shipping_line]
        self.assertEqual(len(shipping_lines), 1)
        self.assertAlmostEqual(shipping_lines[0].unit_price, 20.0, places=2)
        self.assertEqual(order.shipping_method.id, m2.id)

    async def test_weight_based_pricing_sums_line_weight(self):
        """Weight-based pricing gathers weight from the order's product lines."""
        ShippingMethod = get_model("ShippingMethod")
        ShippingPriceRule = get_model("ShippingPriceRule")
        product = await self._shipping_product()
        method = await ShippingMethod.create(
            name="Courier", product=product.id, delivery_type="Based on Weight",
        )
        await ShippingPriceRule.create(
            shipping_method=method.id, min_value=0.0, max_value=5.0,
            price_type="Fixed Amount", price=7.5,
        )
        await ShippingPriceRule.create(
            shipping_method=method.id, min_value=5.0, max_value=100.0,
            price_type="Fixed Amount", price=20.0,
        )
        # 3 units * 2.5kg = 7.5kg => second rule => $20
        variant = await self._create_storable_variant("Heavy Widget", weight=2.5)
        order = await self._order_with_lines(
            [{"product_variant": variant.id, "quantity": 3, "unit_price": 100.0}]
        )

        price = await order.apply_shipping_method(method)
        self.assertAlmostEqual(price, 20.0, places=2)


class TestShippingOnAConfirmedOrder(TestCase):
    """A confirmed order's lines stay open, and shipping is one of them: a late
    re-delivery or a freight charge agreed afterwards is added to the order, not refused.
    A closed order — Done or Cancelled — is refused by the server, not only by a hidden
    button."""

    # Borrowed rather than inherited, so the other class's tests do not run twice.
    _shipping_product = TestApplyShippingMethod._shipping_product
    _order_with_lines = TestApplyShippingMethod._order_with_lines

    async def _confirmed(self, price=40.0):
        Product = get_model("Product")
        product = await Product.create(name="Service Widget", track_inventory=False)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        order = await self._order_with_lines(
            [{"product_variant": variant.id, "quantity": 1, "unit_price": price}]
        )
        await order.action_confirm()
        return await get_model("SaleOrder").filter(id=order.id).first()

    async def _method(self, name, price):
        return await get_model("ShippingMethod").create(
            name=name, product=(await self._shipping_product()).id,
            delivery_type="Fixed Price", fixed_price=price,
        )

    async def test_a_sales_user_can_add_shipping_after_confirmation(self):
        # Staged as the seller's own order in the seller's company, so the record rules let
        # them see it and what is checked is the confirmed-order freeze alone.
        seller = await self.role_user("sales_user_group")
        order = await self._confirmed()
        await get_model("SaleOrder").filter(id=order.id).update(
            user=seller.id, company=seller.default_company_id
        )
        method = await self._method("Courier", 12.0)
        async with self.act_as_role("sales_user_group"):
            wizard = await get_model("AddShippingWizard").new(
                {"order": order.id, "shipping_method": method.id}
            )
            await wizard.action_confirm()

        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.fetch_related("lines")
        shipping = [line for line in order.lines if line.is_shipping_line]
        self.assertEqual([line.unit_price for line in shipping], [12.0])
        self.assertEqual(order.shipping_method_id, method.id)

    async def test_an_invoiced_shipping_charge_stays_when_another_is_added(self):
        order = await self._confirmed()
        await order.apply_shipping_method(await self._method("First Drop", 10.0))
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.fetch_related("lines")
        billed = next(line for line in order.lines if line.is_shipping_line)
        # Delivered: the charge is now history, and a second delivery is a second charge.
        await billed.update(qty_delivered=1.0)

        await order.apply_shipping_method(await self._method("Re-delivery", 15.0))
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.fetch_related("lines")
        self.assertEqual(
            sorted(line.unit_price for line in order.lines if line.is_shipping_line), [10.0, 15.0]
        )

    async def test_a_cancelled_order_refuses_shipping(self):
        order = await self._confirmed()
        await order.action_cancel()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        method = await self._method("Too Late", 5.0)
        with self.assertRaises(UserError):
            await order.apply_shipping_method(method)
        with self.assertRaises(UserError):
            await order.action_add_shipping()
