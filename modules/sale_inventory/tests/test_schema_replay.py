# SPDX-License-Identifier: Apache-2.0
"""Fixture for the sale_inventory data migrations (schema_changes.yaml).

Run with:
    ./fullfinity-server -c config.yaml test --module sale_inventory -k replay
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx

from fullfinity.modules.sale_inventory.migrations import (
    attribute_existing_deliveries_to_their_sale_order,
    clear_kit_line_procurement,
    release_default_lead_time_to_inherit_the_product,
    rename_on_order_line_procurement_to_on_demand,
)


class TestLineProcurementRenameReplay(TestCase):
    """A line stored the old way — procurement "On Order" — must come out as "On Demand"."""

    async def _line(self, description, procurement):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Pricelist = get_model("Pricelist")
        Contact = get_model("Contact")

        product = await Product.create(name=f"Replay {description} Product", track_inventory=True)
        variant = await ProductVariant.filter(product=product.id).first()
        pricelist = await Pricelist.filter(active=True).first()
        customer = await Contact.create(name=f"Replay {description} Customer", is_customer=True)

        order = await SaleOrder.create(contact=customer.id, pricelist=pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description=description,
            quantity=1,
            unit_price=10.0,
        )
        line_id = line[0].id if hasattr(line, "__getitem__") else line.id

        env = env_ctx.get()
        # Raw SQL: "On Order" is no longer an offered choice so the ORM would refuse it,
        # but it is exactly what an un-migrated database holds.
        await env.conn.execute(
            "UPDATE saleorderline SET procurement = $1 WHERE id = $2", procurement, line_id
        )
        return env, line_id

    async def test_the_old_value_is_carried_across(self):
        env, line_id = await self._line("Old value", "On Order")

        await rename_on_order_line_procurement_to_on_demand(env)

        # Straight from the database: the migration writes SQL, so the ORM's cached
        # instance would still answer with the pre-migration value.
        value = await env.conn.fetchval(
            "SELECT procurement FROM saleorderline WHERE id = $1", line_id
        )
        self.assertEqual(value, "On Demand")

    async def test_replay_is_idempotent_and_leaves_others_alone(self):
        env, on_demand_id = await self._line("Already migrated", "On Demand")
        _env, to_stock_id = await self._line("Stocked", "To Stock")

        await rename_on_order_line_procurement_to_on_demand(env)
        await rename_on_order_line_procurement_to_on_demand(env)

        self.assertEqual(
            await env.conn.fetchval(
                "SELECT procurement FROM saleorderline WHERE id = $1", on_demand_id
            ),
            "On Demand",
        )
        self.assertEqual(
            await env.conn.fetchval(
                "SELECT procurement FROM saleorderline WHERE id = $1", to_stock_id
            ),
            "To Stock",
            "a line that never used demand-driven supply must not be touched",
        )


class TestCopiedKitLineProcurementCleared(TestCase):
    """`data` id=3: the value COPIED onto a kit line from the kit product is dropped.

    A kit line's Procurement is a real instruction — it sources the kit's components, and it
    is the field that carries Dropship — so a salesperson's choice survives. What goes is the
    copy the product-selection effect used to make from a phantom product whose own
    Procurement decides nothing; matching it is what tells the two apart.
    """

    async def _kit_line(self, kit_trigger, line_procurement, suffix):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Pricelist = get_model("Pricelist")
        Contact = get_model("Contact")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")

        component = await Product.create(name=f"Replay Component {suffix}", track_inventory=True)
        component_variant = await ProductVariant.filter(product=component).first()

        kit = await Product.create(name=f"Replay Sold Kit {suffix}", is_kit=True)
        kit_variant = await ProductVariant.filter(product=kit).first()
        bom = await Bom.create(product=kit, quantity=1.0)
        await BomLine.create(bom=bom, component_variant=component_variant, quantity=2.0)

        pricelist = await Pricelist.filter(active=True).first()
        customer = await Contact.create(name=f"Replay Kit Customer {suffix}", is_customer=True)
        order = await SaleOrder.create(contact=customer.id, pricelist=pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id, display_type="Product", product_variant=kit_variant.id,
            description=f"Kit line {suffix}", quantity=1, unit_price=100.0,
        )
        line_id = line[0].id if hasattr(line, "__getitem__") else line.id

        env = env_ctx.get()
        # Raw SQL both times: creating a Kit BoM now settles the product's Procurement, and
        # the effect no longer copies it — so this stages the rows an older database holds.
        await env.conn.execute(
            "UPDATE product SET procurement_trigger = $1 WHERE id = $2", kit_trigger, kit.id
        )
        await env.conn.execute(
            "UPDATE saleorderline SET procurement = $1 WHERE id = $2", line_procurement, line_id
        )
        return env, line_id

    async def _procurement(self, env, line_id):
        return await env.conn.fetchval(
            "SELECT procurement FROM saleorderline WHERE id = $1", line_id
        )

    async def test_the_copied_value_is_dropped(self):
        env, line_id = await self._kit_line("On Demand", "On Demand", "copied")

        await clear_kit_line_procurement(env)

        self.assertIsNone(await self._procurement(env, line_id))

    async def test_a_deliberate_choice_survives(self):
        """It differs from what the effect would have written, so a human wrote it."""
        env, line_id = await self._kit_line("On Demand", "To Order", "deliberate")

        await clear_kit_line_procurement(env)

        self.assertEqual(await self._procurement(env, line_id), "To Order")

    async def test_dropship_on_a_kit_is_never_touched(self):
        """The one mode that has always worked on a kit line must keep working."""
        env, line_id = await self._kit_line("To Stock", "Dropship", "dropship")

        await clear_kit_line_procurement(env)

        self.assertEqual(await self._procurement(env, line_id), "Dropship")

    async def test_replay_is_idempotent(self):
        env, line_id = await self._kit_line("On Demand", "On Demand", "idempotent")

        await clear_kit_line_procurement(env)
        await clear_kit_line_procurement(env)

        self.assertIsNone(await self._procurement(env, line_id))


class TestDefaultLeadTimeReleasedToInherit(TestCase):
    """`data` id=5: a variant still holding the old `default=0` is freed to inherit.

    Before the product-level setting existed, every variant stored 0 unless someone typed
    over it. A stored value now means "override", so leaving those 0s in place would make
    the new product setting inert — the variants would keep overriding it back to same-day.
    """

    async def _variant(self, name, stored_lead):
        Product = get_model("Product")
        product = await Product.create(name=f"Replay Lead {name}", track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()

        env = env_ctx.get()
        # Raw SQL: the column is nullable now, so this stages exactly what an un-migrated
        # database holds rather than what the current model would write.
        await env.conn.execute(
            "UPDATE productvariant SET customer_lead_time = $1 WHERE id = $2",
            stored_lead,
            variant.id,
        )
        return env, variant.id

    async def test_a_stored_zero_becomes_blank(self):
        env, variant_id = await self._variant("Zero", 0)

        await release_default_lead_time_to_inherit_the_product(env)

        value = await env.conn.fetchval(
            "SELECT customer_lead_time FROM productvariant WHERE id = $1", variant_id
        )
        self.assertIsNone(value, "an untouched variant must fall through to its product")

    async def test_a_real_lead_time_is_never_touched(self):
        env, variant_id = await self._variant("Chosen", 7)

        await release_default_lead_time_to_inherit_the_product(env)
        await release_default_lead_time_to_inherit_the_product(env)

        value = await env.conn.fetchval(
            "SELECT customer_lead_time FROM productvariant WHERE id = $1", variant_id
        )
        self.assertEqual(value, 7, "a lead time somebody chose is a choice, not a default")


class TestDeliveryAttributionReplay(TestCase):
    """A delivery raised before `Transfer.sale_order` existed must still be attributed.

    Which transfers belong to an order used to be reconstructed by walking the chain from
    the legs its demand pointed at. It is now a foreign key, so a database upgraded into
    that field holds NULL on every row that predates it — and every order would report no
    deliveries until this hook fills them in.
    """

    async def _confirmed_order_with_delivery(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Pricelist = get_model("Pricelist")
        Contact = get_model("Contact")

        product = await Product.create(name="Replay Delivered Product", track_inventory=True)
        variant = await ProductVariant.filter(product=product.id).first()
        pricelist = await Pricelist.filter(active=True).first()
        customer = await Contact.create(name="Replay Delivery Customer", is_customer=True)

        order = await SaleOrder.create(contact=customer.id, pricelist=pricelist.id)
        await SaleOrderLine.create(
            order=order.id, display_type="Product", product_variant=variant.id,
            description="Replay Delivered Product", quantity=2, unit_price=10.0,
        )
        await order.action_confirm()
        return await SaleOrder.filter(id=order.id).first()

    async def test_replay_fills_the_key_on_rows_that_predate_it(self):
        Transfer = get_model("Transfer")
        order = await self._confirmed_order_with_delivery()

        legs = await Transfer.filter(sale_order=order.id).all()
        if not legs:
            self.skipTest("no delivery raised for this fixture; nothing to attribute")
        leg_ids = sorted(t.id for t in legs)

        env = env_ctx.get()
        await env.conn.execute(
            "UPDATE transfer SET sale_order_id = NULL WHERE id = ANY($1::bigint[])", leg_ids
        )
        await attribute_existing_deliveries_to_their_sale_order(env)

        restored = await Transfer.filter(id__in=leg_ids).bypass_cache().all()
        self.assertEqual(
            sorted(t.id for t in restored if t.sale_order_id == order.id), leg_ids,
            "every leg the walk would have found must come back attributed to the order",
        )
