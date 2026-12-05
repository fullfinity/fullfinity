# SPDX-License-Identifier: Apache-2.0
"""Fixture for the sale_mrp ledger: `data` id=1 — production for a sale becomes assigned supply."""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase

from fullfinity.modules.sale_mrp.migrations import assign_production_to_the_sales_it_serves


class AssignProductionToTheSalesItServesTest(TestCase):
    async def test_an_open_order_is_assigned_to_its_sale_and_a_replay_changes_nothing(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        component = (await Product.create(name="Replay SM Component", track_inventory=True))[0]
        component_variant = await ProductVariant.filter(product=component.id).first()
        finished = (await Product.create(name="Replay SM Finished", track_inventory=True,
                                         procurement_trigger="To Stock", sale_price=100.0))[0]
        variant = await ProductVariant.filter(product=finished.id).first()
        bom = (await get_model("Bom").create(product=finished.id, quantity=1.0))[0]
        await get_model("BomLine").create(bom=bom.id, component_variant=component_variant.id, quantity=1.0)
        route = (await get_model("Route").create(name="Replay SM Make", code="RSM-MFG", route_type="Supply",
                                                 active=True, applies_to_product=True))[0]
        await get_model("RouteStep").create(route=route.id, sequence=10, name="Make", action="Manufacture",
                                            auto_confirm=True)
        await finished.update(routes=[["set", [route.id]]], procurement_trigger="To Order")
        currency = await get_model("Currency").filter().first()
        pricelist = await get_model("Pricelist").filter(active=True).first() or (
            await get_model("Pricelist").create(name="Replay", currency=currency.id))[0]
        customer = (await get_model("Contact").create(name="Replay SM Customer"))[0]
        order = (await get_model("SaleOrder").create(contact=customer.id, pricelist=pricelist.id))[0]
        await get_model("SaleOrderLine").create(order=order.id, display_type="Product", description="Replay",
                                                product_variant=variant.id, quantity=3, unit_price=100.0)
        await order.action_confirm()

        SupplyAssignment = get_model("SupplyAssignment")
        written = await SupplyAssignment.filter(product_variant=variant.id).all()
        self.assertTrue(written, "procurement itself must assign the order it raises")
        await SupplyAssignment.delete(written)  # the database as it was before the change

        env = env_ctx.get()
        await assign_production_to_the_sales_it_serves(env)
        await assign_production_to_the_sales_it_serves(env)  # a replay changes nothing

        rows = await SupplyAssignment.filter(product_variant=variant.id).all()
        self.assertEqual([(row.basis, round(row.quantity, 3)) for row in rows], [("To Order", 3.0)])
        self.assertIsNotNone(rows[0].supply_manufacturing_order_id)
