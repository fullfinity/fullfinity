# SPDX-License-Identifier: Apache-2.0
"""Cross-sell: a quote can pull in its products' optional products as lines."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestOptionalProductsUpsell(TestCase):
    async def _make(self):
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        customer = await Contact.create(name="Upsell Customer", is_customer=True)
        main = await Product.create(name="Camera Body", track_inventory=False, sale_price=500.0)
        main_v = await ProductVariant.filter(product=main.id).first()
        opt = await Product.create(name="Camera Strap", track_inventory=False, sale_price=25.0)
        opt_v = await ProductVariant.filter(product=opt.id).first()
        # Strap is an optional/cross-sell product of the camera body (variant-level).
        await main_v.update(optional_products=[["link", opt_v.id]])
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

    async def test_template_and_variant_optionals_are_unioned(self):
        """A variant's effective optionals = the product's shared set + its own extras."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        customer = await Contact.create(name="Bed Customer", is_customer=True)
        bed = await Product.create(name="Platform Bed", track_inventory=False, sale_price=800.0)
        bed_v = await ProductVariant.filter(product=bed.id).first()

        protector = await Product.create(name="Mattress Protector", track_inventory=False, sale_price=40.0)
        protector_v = await ProductVariant.filter(product=protector.id).first()
        king_sheets = await Product.create(name="King Sheet Set", track_inventory=False, sale_price=60.0)
        king_sheets_v = await ProductVariant.filter(product=king_sheets.id).first()

        # Shared cross-sell on the template; a variant-specific extra on the variant.
        await bed.update(optional_products=[["link", protector_v.id]])
        await bed_v.update(optional_products=[["link", king_sheets_v.id]])

        effective = {v.id for v in await bed_v.get_optional_variants()}
        self.assertEqual(effective, {protector_v.id, king_sheets_v.id})

        order = await SaleOrder.create(contact=customer)
        await SaleOrderLine.create(
            order=order,
            display_type="Product",
            description="Platform Bed",
            product_variant=bed_v,
            quantity=1,
            unit_price=800.0,
        )
        added = await order.action_add_optional_products()
        self.assertEqual(added, 2)

    async def test_sale_description_variant_overrides_template(self):
        """Effective sales description: variant override wins, else the product's."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        prod = await Product.create(
            name="Desk Lamp",
            track_inventory=False,
            sale_price=30.0,
            sale_description="Warm LED desk lamp",
        )
        variant = await ProductVariant.filter(product=prod.id).first()

        # No variant override -> inherits the product's description.
        self.assertEqual(await variant.get_sale_description(), "Warm LED desk lamp")

        # Variant override wins.
        await variant.update(sale_description="Warm LED desk lamp (matte black)")
        self.assertEqual(await variant.get_sale_description(), "Warm LED desk lamp (matte black)")
