# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Route(Model):
    _verbose_name = "Route"
    _track = True
    _order_by = ["sequence ASC", "name ASC"]
    # A system route's code is built from its warehouse's code, and a warehouse code is unique
    # only within its company — two companies' "Main" warehouses are both "M". Unique across
    # the database, the second warehouse's set-up found the FIRST one's route by its code and
    # rebuilt that route's steps onto its own locations, so each company's receipts and
    # manufacturing walked the other's stock. Unique per warehouse, as transfer types are.
    _unique_together = [("code", "warehouse")]

    name = Char(max_length=255, required=True, description="Route Name", translate=True)
    active = Boolean(default=True, description="Active")
    code = Char(max_length=50, description="Code")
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
        hint=(
            "Reception: Supplier to warehouse.\n"
            "Delivery: Warehouse to customer.\n"
            "Internal: Between locations.\n"
            "Supply: Replenishment (Buy/Transfer/Manufacture)."
        ),
    )

    # NOT applicability — this marks a Supply route as one a user may pick on a product.
    # It filters the product form's Supply Method picker and drives `has_supply_routes`.
    # (The sibling applies_to_warehouse/category/contact flags were removed: they only fed
    # a route-matching fallback that a provisioned warehouse never reached.)
    applies_to_product = Boolean(
        default=False,
        description="Selectable on Products",
        hint="Offer this supply route in the Supply Method picker on the product form.",
    )

    applies_to_sale_order = Boolean(
        default=False,
        description="Selectable on Sales Orders",
        hint="Offer this route as a per-line Route Override on a sales order — for a line "
        "that should be dropshipped or supplied differently from the rest of the order.",
    )

    # The steps that make up this route
    steps = OneToMany(related_model="RouteStep", related_name="route", clone=True)

    # Declares the Product <-> Route relation. Procurement reads it from the PRODUCT side
    # (`product.routes`, six call sites); base inventory does not declare that field, so it
    # exists as this relation's auto-generated reverse. Managed from the product form.
    products = ManyToMany(
        "Product",
        through="FkProductRoute",
        related_name="routes",
        description="Products",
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
                    key=lambda r: r.sequence,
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

        # No applicability fallback: the only caller (`Transfer._create_route_chain`) asks
        # for Reception / Delivery / Internal and always passes a warehouse, and every
        # warehouse is generated with an is_system route of each — which cannot be deleted.
        # The old fallback scanned all routes and matched them against per-route scope
        # flags; it was unreachable in a provisioned warehouse, and those flags have been
        # removed with it.
        return None

    async def action_test_route(self):
        """Form-button entry point: say in plain words what this route will do.

        Each step describes itself (`RouteStep.describe_action`) — a stock move reads as a
        location arrow, a supply action names the document it raises. The previous version
        printed source and destination for every step, so a Manufacture step (which raises
        an order and moves nothing) rendered as "? -> ?", and the raw sequence number stood
        in for the step's name.
        """
        await self.fetch_related("steps")
        steps = sorted(self.steps or [], key=lambda s: s.sequence)
        if not steps:
            return {
                "type": "notify",
                "color": "orange",
                # Reads the route and reports; nothing was written, so don't make the
                # view refetch and drop whatever the user is part-way through editing.
                "reload": False,
                "title": t("{route} has no steps", route=self.name),
                "message": t(
                    "Nothing will be procured or moved through this route until a step is "
                    "added to it."
                ),
            }

        parts = []
        for step in steps:
            await step.fetch_related("source_location", "dest_location", "transfer_type")
            confirmed = t("confirmed automatically") if step.auto_confirm else t("left in draft")
            parts.append(f"{step.name or step.action} — {step.describe_action()} ({confirmed})")

        # One line: newlines do not survive a toast, so segments are separated instead.
        # Real routes run to three or four steps, which `summarize_list` shows in full;
        # the cap only bites on a pathological one, where an unreadable toast would be
        # no more use than a count.
        return {
            "type": "notify",
            # Describing the route changes nothing — see the no-steps branch above.
            "reload": False,
            "title": t("{route} · {kind} route", route=self.name, kind=self.route_type),
            "message": summarize_list(parts, limit=4, separator=" · "),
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
            "steps": [],
        }

        for step in sorted(self.steps or [], key=lambda s: s.sequence):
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


