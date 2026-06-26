"""Cross-sell: a quote can pull in its products' optional products as lines."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestOptionalProductsUpsell(TestCase):
    async def _make(self):
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        customer = await Contact.create(name="Upsell Customer", is_customer=True)
        main = await Product.create(name="Camera Body", product_type="Service", sale_price=500.0)
        main_v = await ProductVariant.filter(product=main.id).first()
        opt = await Product.create(name="Camera Strap", product_type="Service", sale_price=25.0)
        opt_v = await ProductVariant.filter(product=opt.id).first()
        # Strap is an optional/cross-sell product of the camera body (variant-level).
        await main_v.update(optional_products=[["L", opt_v.id]])
        return customer, main_v, opt_v

    async def test_add_optional_products_adds_lines(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        customer, main_v, opt_v = await self._make()

        order = await SaleOrder.create(contact=customer)
        await SaleOrderLine.create(
            order=order,
            display_type="Product",
            description="Camera Body",
            product_variant=main_v,
            quantity=1,
            unit_price=500.0,
        )

        added = await order.action_add_optional_products()
        self.assertEqual(added, 1)

        order = await SaleOrder.filter(id=order.id).first()
        await order.fetch_related("lines")
        variant_ids = [l.product_variant_id for l in order.lines if l.display_type == "Product"]
        self.assertIn(opt_v.id, variant_ids)

        # Idempotent — running again adds nothing (already present).
        again = await order.action_add_optional_products()
        self.assertEqual(again, 0)

    async def test_blocked_on_confirmed_order(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        customer, main_v, opt_v = await self._make()
        order = await SaleOrder.create(contact=customer)
        await SaleOrderLine.create(
            order=order,
            display_type="Product",
            description="Camera Body",
            product_variant=main_v,
            quantity=1,
            unit_price=500.0,
        )
        await order.update(state="Confirmed")
        with self.assertRaises(UserError):
            await order.action_add_optional_products()
