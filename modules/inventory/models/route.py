from fullfinity.engine.base import *


class Route(Model):
    _verbose_name = "Route"
    _track = True
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, description="Route Name")
    active = Boolean(default=True, description="Active")
    code = Char(max_length=50, unique=True, description="Code")
    sequence = Integer(
        default=10,
        description="Sequence",
        hint="Priority when multiple routes match (lower = higher priority)",
    )

    # Type of flow this route handles
    route_type = Selection(
        choices=["Reception", "Delivery", "Internal", "Supply"],
        required=True,
        max_length=20,
        description="Route Type",
        hint="Reception: Supplier to warehouse. Delivery: Warehouse to customer. Internal: Between locations. Supply: Replenishment (Buy/Transfer/Manufacture).",
    )

    # Scope flags (multi-scope: a route can apply to several at once).
    # The matching M2M field below is consulted only when the corresponding
    # flag is True.
    applies_to_warehouse = Boolean(
        default=False,
        description="On Warehouses",
        hint="Route applies to the warehouses listed below.",
    )
    applies_to_product = Boolean(
        default=False,
        description="On Products",
        hint="Route applies to the products listed below.",
    )
    applies_to_category = Boolean(
        default=False,
        description="On Categories",
        hint="Route applies to products in the categories listed below.",
    )
    applies_to_contact = Boolean(
        default=False,
        description="On Contacts",
        hint="Route applies when one of the contacts below is on the demand.",
    )

    # The steps that make up this route
    steps = OneToMany(related_model="RouteStep", related_name="route")

    # Applicability links (consulted only when the matching applies_to_* flag is True)
    warehouses = ManyToMany(
        "Warehouse",
        through="FkWarehouseRoute",
        related_name="routes",
        description="Warehouses",
    )
    products = ManyToMany(
        "Product",
        through="FkProductRoute",
        related_name="routes",
        description="Products",
    )
    product_categories = ManyToMany(
        "ProductCategory",
        through="FkProductCategoryRoute",
        related_name="routes",
        description="Product Categories",
    )
    contacts = ManyToMany(
        "Contact",
        through="FkContactRoute",
        related_name="routes",
        description="Contacts",
    )

    # System flag - for auto-generated routes from warehouse presets.
    # Deletion is blocked at the ORM level (the engine auto-protects any model with
    # an is_system Boolean field — see _system_protected in engine/models.py). These
    # routes are auto-managed and other code resolves them by meaning, so removing one
    # breaks procurement; users archive (active=False) instead. Warehouse removal still
    # cleans up its routes via the DB-level ON DELETE CASCADE on the warehouse FK (which
    # bypasses the Python guard), and `allow_system_delete` in ctx is the explicit escape
    # hatch for legitimate programmatic teardown.
    is_system = Boolean(
        default=False,
        description="System Route",
        hint="Auto-generated from warehouse presets. Cannot be deleted.",
    )
    _system_protected_message = (
        "System routes are auto-managed and cannot be deleted. Archive them instead if you no longer need them."
    )

    # Optional warehouse for system routes
    warehouse = ManyToOne(
        "Warehouse",
        related_name="system_routes",
        description="Warehouse",
        on_delete="CASCADE",
        hint="For system routes, the warehouse this route belongs to.",
    )

    def is_pull_route(self):
        """Check if this route uses pull-based logic (demand-driven)."""
        return self.route_type in ["Reception", "Delivery", "Supply"]

    def is_push_route(self):
        """Check if this route uses push-based logic (supply-driven)."""
        return self.route_type == "Internal"

    async def get_applicable_steps(self, product=None, contact=None, quantity=None):
        """Get route steps that match the given conditions."""
        await self.fetch_related("steps")
        applicable = []

        for step in self.steps or []:
            if await step.matches_conditions(
                product=product,
                contact=contact,
                quantity=quantity,
            ):
                applicable.append(step)

        # Sort by sequence
        return sorted(applicable, key=lambda s: s.sequence)

    async def resolve_route(cls, route_type, warehouse=None, product=None, contact=None, line_route=None):
        """
        Resolve the best matching route for the given context.

        Priority:
        0) Per-line override (`line_route`, set on SO/MO line) — wins over everything
        1) Product-level overrides (reception_route/delivery_route M2O, or M2M routes for Supply)
        2) Warehouse-level overrides (warehouse.reception_route/delivery_route/internal_route)
        3) Matching active routes by applicability and sequence
        """
        if line_route and line_route.active and line_route.route_type == route_type:
            return line_route

        if product:
            if route_type == "Supply":
                # Supply routes use M2M (product.routes) — pick first matching by sequence
                await product.fetch_related("routes")
                supply_routes = sorted(
                    [r for r in (product.routes or []) if r.route_type == "Supply"],
                    key=lambda r: r.sequence or 0,
                )
                if supply_routes:
                    return supply_routes[0]
            else:
                await product.fetch_related("reception_route", "delivery_route")
                if route_type == "Reception" and product.reception_route:
                    return product.reception_route
                if route_type == "Delivery" and product.delivery_route:
                    return product.delivery_route

        if warehouse:
            route = None
            if route_type == "Reception":
                route = await warehouse.get_reception_route()
            elif route_type == "Delivery":
                route = await warehouse.get_delivery_route()
            elif route_type == "Internal":
                route = await warehouse.get_internal_route()
            if route:
                return route
            # Fall through to general route search if no warehouse-specific route found

        routes = await cls.filter(route_type=route_type, active=True).order_by("sequence ASC").all()
        for route in routes:
            if await route._matches_applicability(
                warehouse=warehouse,
                product=product,
                contact=contact,
            ):
                return route

        return None

    async def _matches_applicability(self, warehouse=None, product=None, contact=None):
        """Check route applicability across all enabled scopes.

        OR semantics: matching ANY enabled scope makes the route applicable.
        At least one applies_to_* flag must be True for a route to be usable
        (validated separately).
        """
        if self.applies_to_warehouse and warehouse:
            await self.fetch_related("warehouse", "warehouses")
            if self.warehouse and self.warehouse.id == warehouse.id:
                return True
            if any(w.id == warehouse.id for w in (self.warehouses or [])):
                return True

        if self.applies_to_product and product:
            await self.fetch_related("products")
            if any(p.id == product.id for p in (self.products or [])):
                return True

        if self.applies_to_category and product:
            await product.fetch_related("category")
            if product.category:
                await self.fetch_related("product_categories")
                for category in self.product_categories or []:
                    if await self._category_matches(product.category, category):
                        return True

        if self.applies_to_contact and contact:
            await self.fetch_related("contacts")
            if any(c.id == contact.id for c in (self.contacts or [])):
                return True

        return False

    async def action_test_route(self):
        """Form-button entry point: simulate this route with no inputs and show
        the resulting step structure as a notification. Useful for verifying
        that locations and transfer types are wired up correctly."""
        result = await self.action_simulate()
        lines = [f"Route: {result['route']['name']} ({result['route']['type']})"]
        for step in result["steps"]:
            arrow = f"{step['source_location'] or '?'} -> {step['dest_location'] or '?'}"
            tt = f" [{step['transfer_type']}]" if step["transfer_type"] else ""
            lines.append(f"  {step['sequence']}. {step['action']}: {arrow}{tt}")
        if not result["steps"]:
            lines.append("  (no steps configured)")
        return {
            "type": "notification",
            "message": "\n".join(lines),
        }

    async def action_simulate(self, product=None, contact=None, warehouse=None, quantity=None):
        """Preview how this route would resolve for a given demand, without committing anything.

        Returns a dict describing each step that would fire, its action, locations,
        transfer type, and whether it matched. Intended for the 'Test Route' button
        in the form view, so users can debug route configuration before confirming
        a sales/manufacturing order.
        """
        await self.fetch_related("steps")

        result = {
            "route": {"id": self.id, "name": self.name, "code": self.code, "type": self.route_type},
            "input": {
                "product": product.name if product else None,
                "contact": contact.name if contact else None,
                "warehouse": warehouse.name if warehouse else None,
                "quantity": quantity,
            },
            "applicable": await self._matches_applicability(warehouse=warehouse, product=product, contact=contact),
            "steps": [],
        }

        for step in sorted(self.steps or [], key=lambda s: s.sequence or 0):
            matched = await step.matches_conditions(
                product=product,
                contact=contact,
                quantity=quantity,
            )
            await step.fetch_related("source_location", "dest_location", "transfer_type")
            result["steps"].append(
                {
                    "sequence": step.sequence,
                    "name": step.name,
                    "action": step.action,
                    "source_location": step.source_location.complete_name if step.source_location else None,
                    "dest_location": step.dest_location.complete_name if step.dest_location else None,
                    "transfer_type": step.transfer_type.name if step.transfer_type else None,
                    "auto_confirm": step.auto_confirm,
                    "delay_days": step.delay_days,
                    "matched": matched,
                }
            )

        return result

    async def _category_matches(self, category, target_category):
        """Check if category matches target or is a child of target.

        Uses cycle detection to prevent infinite loops if category
        hierarchy has circular references.
        """
        if category.id == target_category.id:
            return True

        visited = {category.id}
        current = category

        while current.parent:
            await current.fetch_related("parent")
            current = current.parent

            # Prevent infinite loop from circular hierarchy
            if current.id in visited:
                break
            visited.add(current.id)

            if current.id == target_category.id:
                return True

        return False


# Junction tables for ManyToMany relationships
class FkWarehouseRoute(Model):
    _verbose_name = "Warehouse Route Link"

    warehouse = ManyToOne(
        "Warehouse",
        related_name="warehouse_route_links",
        on_delete="CASCADE",
        required=True,
    )
    route = ManyToOne(
        "Route",
        related_name="route_warehouse_links",
        on_delete="CASCADE",
        required=True,
    )


class FkProductRoute(Model):
    _verbose_name = "Product Route Link"

    product = ManyToOne(
        "Product",
        related_name="product_route_links",
        on_delete="CASCADE",
        required=True,
    )
    route = ManyToOne(
        "Route",
        related_name="route_product_links",
        on_delete="CASCADE",
        required=True,
    )


class FkProductCategoryRoute(Model):
    _verbose_name = "Product Category Route Link"

    product_category = ManyToOne(
        "ProductCategory",
        related_name="category_route_links",
        on_delete="CASCADE",
        required=True,
    )
    route = ManyToOne(
        "Route",
        related_name="route_category_links",
        on_delete="CASCADE",
        required=True,
    )


class FkContactRoute(Model):
    _verbose_name = "Contact Route Link"

    contact = ManyToOne(
        "Contact",
        related_name="contact_route_links",
        on_delete="CASCADE",
        required=True,
    )
    route = ManyToOne(
        "Route",
        related_name="route_contact_links",
        on_delete="CASCADE",
        required=True,
    )
