# SPDX-License-Identifier: Apache-2.0
"""Tests that new products default to the Buy supply route.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module purchase_inventory -k buy_route_default
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestBuyRouteDefault(TestCase):
    async def test_create_applies_buy_route(self):
        """A product created without specifying routes gets the Buy route."""
        Product = get_model("Product")
        buy = await get_model("Route").filter(identifier="buy_route").first()
        self.assertIsNotNone(buy, "buy_route must exist (purchase_inventory data)")

        product = await Product.create(name="Buy Default Storable", track_inventory=True)
        await product.fetch_related("routes")
        route_ids = [r.id for r in (product.routes or [])]
        self.assertIn(buy.id, route_ids, "new product should default to the Buy route")

    async def test_explicit_routes_not_overridden(self):
        """Passing routes explicitly wins over the default."""
        Product = get_model("Product")
        Route = get_model("Route")
        buy = await Route.filter(identifier="buy_route").first()
        # Create with an empty route set explicitly.
        product = await Product.create(name="No Route Storable", track_inventory=True, routes=[])
        await product.fetch_related("routes")
        self.assertEqual(list(product.routes or []), [], "explicit empty routes must be respected")

    async def test_falls_back_to_replacement_buy_route(self):
        """If the seeded buy_route is archived, a user's own Buy supply route is used."""
        Product = get_model("Product")
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")

        # System routes can't be deleted, so the realistic "replace" path is to
        # archive the seed and stand up your own.
        seed = await Route.filter(identifier="buy_route").first()
        if seed:
            await seed.update(active=False)

        replacement = await Route.create(
            name="Custom Buy",
            code="CBUY",
            route_type="Supply",
            applies_to_product=True,
        )
        await RouteStep.create(route=replacement, sequence=10, name="Buy", action="Buy")

        product = await Product.create(name="Fallback Storable", track_inventory=True)
        await product.fetch_related("routes")
        route_ids = [r.id for r in (product.routes or [])]
        self.assertIn(replacement.id, route_ids, "should fall back to a replacement Buy supply route")

    async def test_default_is_declared_as_a_command(self):
        """The routes default is written in command notation — what create persists."""
        Product = get_model("Product")
        buy = await get_model("Route").filter(identifier="buy_route").first()
        holder = await Product.new({})
        defaults = {"routes": await Product._fields["routes"].get_default(holder)}
        self.assertEqual(
            defaults.get("routes"), [["link", buy.id]], "default should be command notation, not bare instances"
        )

    async def test_new_resolves_command_to_chip(self):
        """The new-record form path (new()) resolves the [link, id] command default to
        a Route instance so the form can render a chip."""
        Product = get_model("Product")
        buy = await get_model("Route").filter(identifier="buy_route").first()
        instance = await Product.new({})
        routes = instance._data.get("routes") or []
        route_ids = [r.id for r in routes]
        self.assertIn(buy.id, route_ids, "new() should resolve the Buy command default to an instance")


class TestO2MDefaultOnCreate(TestCase):
    def _install_steps_default(self):
        """Install a [create, {...}] default on Route.steps for the test; returns a restore fn."""
        Route = get_model("Route")
        steps_field = Route._fields["steps"]
        original = steps_field.default
        steps_field.default = lambda _=None: [["create", {"name": "Auto Step", "action": "Buy"}]]
        return lambda: setattr(steps_field, "default", original)

    async def test_o2m_default_creates_children(self):
        """An OneToMany default expressed as a [create, {...}] command creates child rows
        on create."""
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")
        restore = self._install_steps_default()
        try:
            route = await Route.create(name="O2M Default Route", code="O2MD", route_type="Supply")
            steps = await RouteStep.filter(route=route.id).all()
            self.assertEqual(len(steps), 1, "O2M default should have created one child step")
            self.assertEqual(steps[0].action, "Buy")
        finally:
            restore()

    async def test_new_resolves_o2m_default_to_rows(self):
        """The new-record form path resolves a [create, {...}] O2M default to draft child
        rows so the lines grid can render them."""
        Route = get_model("Route")
        restore = self._install_steps_default()
        try:
            instance = await Route.new({})
            steps = instance._data.get("steps") or []
            self.assertEqual(len(steps), 1, "new() should resolve one draft O2M row")
            self.assertEqual(steps[0].action, "Buy")
            self.assertIsNone(steps[0]._data.get("id"), "draft row should be unsaved (no id)")
        finally:
            restore()

    async def test_o2m_default_serializes_for_form(self):
        """The /api/ui-effect path serializes the draft rows so the form receives
        renderable row-dicts (field values, no real id)."""
        from fullfinity.engine.utils import serialize

        Route = get_model("Route")
        restore = self._install_steps_default()
        try:
            instance = await Route.new({})
            data = await serialize(instance, ["steps", "steps__name", "steps__action"])
            rows = data.get("steps") or []
            self.assertEqual(len(rows), 1, "serialized default should expose one row")
            self.assertEqual(rows[0].get("action"), "Buy")
            self.assertFalse(rows[0].get("id"), "row should have no real id (form assigns a VirtualID)")
        finally:
            restore()


class TestSystemRouteProtection(TestCase):
    async def test_system_route_cannot_be_deleted(self):
        """A system route raises on delete and stays in the DB."""
        Route = get_model("Route")
        seed = await Route.filter(identifier="buy_route").first()
        self.assertIsNotNone(seed)
        with self.assertRaises(UserError):
            await seed.delete()
        still_there = await Route.filter(identifier="buy_route").first()
        self.assertIsNotNone(still_there, "system route must survive a blocked delete")

    async def test_non_system_route_deletes_normally(self):
        """A user-created route deletes without obstruction."""
        Route = get_model("Route")
        route = await Route.create(name="Disposable", code="DISP", route_type="Supply")
        await route.delete()
        self.assertIsNone(await Route.filter(id=route.id).first())

    async def test_escape_hatch_allows_system_delete(self):
        """allow_system_delete context overrides the guard for programmatic teardown."""
        Route = get_model("Route")
        route = await Route.create(
            name="Sys Disposable",
            code="SDISP",
            route_type="Supply",
            is_system=True,
        )
        await route.with_ctx(allow_system_delete=True).delete()
        self.assertIsNone(await Route.filter(id=route.id).first())
