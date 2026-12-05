# SPDX-License-Identifier: Apache-2.0
"""Fixtures for the sale_purchase data migrations (schema_changes.yaml).

Every hook here carries a database off a shape this module no longer ships, so none of
them can lean on the seed to build their "before" — the Dropship route these tests
migrate away from is exactly the thing that stopped being seeded. Each test stands the
old world up itself, which is also what makes it a real fixture rather than a skip.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_purchase -k replay
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx

from fullfinity.modules.sale_purchase.migrations import (
    assign_purchases_to_the_sales_they_serve,
    move_dropship_from_route_to_procurement,
    retire_the_dropship_route,
    stop_auto_confirming_dropship_purchases,
)


async def _legacy_dropship_route(auto_confirm=False):
    """Recreate the Dropship route as databases built before its retirement hold it.

    The step's action is `Pull` rather than the `Dropship` it shipped with: that choice
    has been removed along with the route, and what these hooks key on is the route code
    and the step's identifier, never the action.
    """
    Route = get_model("Route")
    RouteStep = get_model("RouteStep")

    route = await Route.filter(code="DROPSHIP").first()
    if not route:
        route = await Route.create(
            name="Dropship", code="DROPSHIP", route_type="Supply",
            applies_to_product=True, is_system=True,
        )
    route = route[0] if hasattr(route, "__getitem__") else route
    step = await RouteStep.filter(identifier="dropship_route_step").first()
    if not step:
        await RouteStep.create(
            identifier="dropship_route_step", route=route.id, sequence=10,
            name="Dropship from Vendor", action="Pull", auto_confirm=auto_confirm,
        )
    return route


class TestDropshipProcurementReplay(TestCase):
    """A line set up the old way — dropship chosen as a Route — must come out the new way."""

    async def test_route_selection_is_carried_onto_procurement(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Pricelist = get_model("Pricelist")
        Contact = get_model("Contact")

        dropship = await _legacy_dropship_route()

        product = await Product.create(name="Replay DS Product", track_inventory=True)
        variant = await ProductVariant.filter(product=product.id).first()
        pricelist = await Pricelist.filter(active=True).first()
        customer = await Contact.create(name="Replay DS Customer", is_customer=True)

        order = await SaleOrder.create(contact=customer.id, pricelist=pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Chosen the old way",
            quantity=1,
            unit_price=10.0,
            route=dropship.id,
        )
        line_id = line[0].id if hasattr(line, "__getitem__") else line.id

        env = env_ctx.get()
        await move_dropship_from_route_to_procurement(env)

        # Read straight from the database: the migration writes SQL, and the ORM's cached
        # instance would otherwise answer with the pre-migration value.
        value = await env.conn.fetchval(
            "SELECT procurement FROM saleorderline WHERE id = $1", line_id
        )
        self.assertEqual(value, "Dropship")

    async def test_replay_is_idempotent_and_leaves_others_alone(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Pricelist = get_model("Pricelist")
        Contact = get_model("Contact")

        await _legacy_dropship_route()

        product = await Product.create(name="Replay Plain Product", track_inventory=True)
        variant = await ProductVariant.filter(product=product.id).first()
        pricelist = await Pricelist.filter(active=True).first()
        customer = await Contact.create(name="Replay Plain Customer", is_customer=True)

        order = await SaleOrder.create(contact=customer.id, pricelist=pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id, display_type="Product", product_variant=variant.id,
            description="Untouched", quantity=1, unit_price=10.0, procurement="To Stock",
        )
        line_id = line[0].id if hasattr(line, "__getitem__") else line.id

        env = env_ctx.get()
        await move_dropship_from_route_to_procurement(env)
        await move_dropship_from_route_to_procurement(env)

        value = await env.conn.fetchval(
            "SELECT procurement FROM saleorderline WHERE id = $1", line_id
        )
        self.assertEqual(value, "To Stock", "an explicit setting must survive")


class TestDropshipAutoConfirmReplay(TestCase):
    """The dropship commitment goes back to the buyer, once, on an existing database.

    `apply_once` fixes the seed clobbering user config going forward, but by definition
    skips records that already exist — so without this hook every existing database would
    stay on the old auto-confirm behaviour forever.
    """

    async def test_auto_confirm_is_turned_off_once(self):
        RouteStep = get_model("RouteStep")
        env = env_ctx.get()

        # Built ON, not patched on afterwards: the pre-migration state is what the old
        # seed wrote at install, and a fixture that has to flip the row first is proving
        # its own setup as much as the hook.
        await _legacy_dropship_route(auto_confirm=True)
        step = await RouteStep.filter(identifier="dropship_route_step").first()
        self.assertTrue(
            await env.conn.fetchval(
                "SELECT auto_confirm FROM routestep WHERE id = $1", step.id
            ),
            "the 'before' this hook migrates has to actually be in the database",
        )

        await stop_auto_confirming_dropship_purchases(env)

        # Straight from the database: the migration writes SQL, so the ORM's cached
        # instance would still answer with the pre-migration value.
        value = await env.conn.fetchval(
            "SELECT auto_confirm FROM routestep WHERE id = $1", step.id
        )
        self.assertFalse(value, "the buyer confirms the vendor commitment")

    async def test_replay_leaves_a_deliberate_choice_alone(self):
        """Once carried across, the setting is the user's — a later replay must not
        reach in and re-apply itself to a step they turned back on."""
        RouteStep = get_model("RouteStep")
        env = env_ctx.get()

        await _legacy_dropship_route(auto_confirm=True)
        step = await RouteStep.filter(identifier="dropship_route_step").first()

        await stop_auto_confirming_dropship_purchases(env)
        await stop_auto_confirming_dropship_purchases(env)  # idempotent

        value = await env.conn.fetchval(
            "SELECT auto_confirm FROM routestep WHERE id = $1", step.id
        )
        self.assertFalse(value)


class TestDropshipRouteRetirementReplay(TestCase):
    """The route goes, and nothing it still meant goes with it."""

    async def test_a_product_dropshipped_by_route_says_so_in_procurement(self):
        Product = get_model("Product")
        env = env_ctx.get()

        route = await _legacy_dropship_route()
        product = await Product.create(name="Retire DS Product", track_inventory=True)
        product = product[0] if hasattr(product, "__getitem__") else product
        await product.update(routes=[["link", [route.id]]])

        await retire_the_dropship_route(env)

        value = await env.conn.fetchval(
            "SELECT procurement_trigger FROM product WHERE id = $1", product.id
        )
        self.assertEqual(
            value, "Dropship",
            "the route was the only thing making this product a dropship — losing it "
            "silently would stop the goods being ordered",
        )

    async def test_a_product_that_already_chose_something_else_is_left_alone(self):
        """Procurement and the route could contradict each other, and Procurement is the
        field that wins now — so a deliberate answer is never overwritten by the route's."""
        Product = get_model("Product")
        env = env_ctx.get()

        route = await _legacy_dropship_route()
        product = await Product.create(
            name="Retire Contradictory Product", track_inventory=True,
            procurement_trigger="To Order",
        )
        product = product[0] if hasattr(product, "__getitem__") else product
        await product.update(routes=[["link", [route.id]]])

        await retire_the_dropship_route(env)

        value = await env.conn.fetchval(
            "SELECT procurement_trigger FROM product WHERE id = $1", product.id
        )
        self.assertEqual(value, "To Order")

    async def test_auto_confirm_is_carried_onto_the_setting(self):
        """The flag was the only thing the route still meant; it has to land in Settings.

        Asked per company, not through the ambient one: the setting is company-scoped and
        the flag it comes from was a single global row, so the hook writes it for every
        company — and every consumer asks about a specific company's order.
        """
        Configuration = get_model("Configuration")
        Company = get_model("Company")
        env = env_ctx.get()

        await _legacy_dropship_route(auto_confirm=True)
        company = await Company.filter().order_by("id ASC").first()

        await retire_the_dropship_route(env)

        self.assertTrue(
            await Configuration.get_config("purchase_dropship_auto_confirm", company.id),
            "a business that chose to auto-confirm dropships keeps that choice",
        )

    async def test_leaving_it_off_writes_nothing(self):
        """Off is the field's own default, so it stays unstored — the same state a fresh
        install is in. Writing `false` everywhere would look identical and be a lie about
        which companies had ever been configured."""
        env = env_ctx.get()

        await _legacy_dropship_route(auto_confirm=False)
        await retire_the_dropship_route(env)

        rows = await env.conn.fetch(
            "SELECT id FROM companyconfig WHERE key = 'purchase_dropship_auto_confirm'"
        )
        self.assertEqual(list(rows), [])

    async def test_the_route_is_gone_and_the_replay_is_idempotent(self):
        Route = get_model("Route")
        env = env_ctx.get()

        await _legacy_dropship_route()

        await retire_the_dropship_route(env)
        await retire_the_dropship_route(env)  # a second replay finds nothing to do

        self.assertIsNone(
            await Route.filter(code="DROPSHIP").include_archived().first(),
            "dropship is a sourcing mode, not a route",
        )


class AssignPurchasesToTheSalesTheyServeTest(TestCase):
    """`data` id=4: a purchase still open from before assignments existed is assigned to the
    sale order it was raised for, so receiving it still serves that order first."""

    async def test_an_open_purchase_is_assigned_to_its_sale_and_a_replay_changes_nothing(self):
        Contact = get_model("Contact")
        product = (await get_model("Product").create(name="Replay MTO", track_inventory=True, cost_price=0.0))[0]
        vendor = (await Contact.create(name="Replay MTO Vendor", is_vendor=True))[0]
        await get_model("ProductVendor").create(product=product.id, vendor=vendor.id, price=10.0, min_qty=0.0)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        currency = await get_model("Currency").filter().first()
        pricelist = await get_model("Pricelist").filter(active=True).first() or (
            await get_model("Pricelist").create(name="Replay", currency=currency.id))[0]
        customer = (await Contact.create(name="Replay MTO Customer", is_customer=True))[0]
        order = (await get_model("SaleOrder").create(contact=customer.id, pricelist=pricelist.id))[0]
        await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", product_variant=variant.id, description="Replay",
            quantity=4, unit_price=100.0, procurement="To Order",
        )
        await order.action_confirm()

        SupplyAssignment = get_model("SupplyAssignment")
        written = await SupplyAssignment.filter(product_variant=variant.id).all()
        self.assertTrue(written, "procurement itself must assign what it buys")
        await SupplyAssignment.delete(written)  # the database as it was before the change

        env = env_ctx.get()
        await assign_purchases_to_the_sales_they_serve(env)
        await assign_purchases_to_the_sales_they_serve(env)  # a replay changes nothing

        rows = await SupplyAssignment.filter(product_variant=variant.id).all()
        self.assertEqual([(row.basis, row.quantity) for row in rows], [("To Order", 4)])
        self.assertIsNotNone(rows[0].supply_purchase_line_id)

