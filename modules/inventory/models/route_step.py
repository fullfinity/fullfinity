# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RouteStep(Model):
    _verbose_name = "Route Step"
    _order_by = ["sequence ASC"]

    route = ManyToOne(
        "Route",
        related_name="steps",
        required=True,
        on_delete="CASCADE",
        description="Route",
    )
    sequence = Integer(default=10, description="Sequence")
    name = Char(max_length=255, description="Step Name", translate=True)

    # Action type - determines how transfers are created
    action = Selection(
        choices=[
            "Pull",  # Create transfer TO this location (demand-driven)
            "Push",  # Create transfer FROM this location (supply-driven)
            # Supply this warehouse from another one of ours. Owned by base inventory
            # because it moves stock between our own locations and needs nothing that
            # purchase or manufacturing provide — the demand-driven counterpart of
            # ReplenishmentRule's "Transfer" method, which already resupplies on stock
            # level rather than on order.
            "Transfer",
            # Supply actions are owned by the modules that implement them, added via
            # `_selection_add`: purchase_inventory → "Buy", mrp → "Manufacture". Base
            # inventory only knows Pull/Push.
            #
            # A supply action earns a place here only if some module EXECUTES it — every
            # one above has a handler that fires when the step is walked. Dropship had a
            # choice here and never had a handler: its step was never reached, so the
            # action was vocabulary for a route that did nothing. Dropship is a sourcing
            # mode on the product/line (Procurement), not a route.
        ],
        required=True,
        default="Pull",
        max_length=20,
        description="Action",
        hint=(
            "Pull: Create transfer to destination (demand-driven).\n"
            "Push: Create transfer from source when goods arrive (supply-driven)."
        ),
    )

    # When this step fires reactively in response to other transfers.
    # Manual: only when explicitly run as part of a route chain.
    # Push:   when a transfer is validated with dest_location == this step's source_location
    #         (goods arrived; push them onward).
    # Pull:   when a transfer is confirmed with dest_location == this step's dest_location
    #         (demand created; pull stock to fulfill).
    # Replaces the old standalone PushTrigger / PullTrigger models.
    trigger = Selection(
        choices=["Manual", "Push", "Pull"],
        default="Manual",
        max_length=20,
        description="Trigger",
        hint="When this step fires reactively. Manual = only as part of a route chain.",
    )

    # Locations for this step
    source_location = ManyToOne(
        "Location",
        related_name="route_steps_from",
        description="Source Location",
        on_delete="SET NULL",
        filter="Q(location_type__neq='Group')",
    )
    dest_location = ManyToOne(
        "Location",
        related_name="route_steps_to",
        description="Destination Location",
        on_delete="SET NULL",
        filter="Q(location_type__neq='Group')",
    )

    # Transfer type to use when creating transfers
    transfer_type = ManyToOne(
        "TransferType",
        related_name="route_steps",
        description="Transfer Type",
        on_delete="SET NULL",
    )

    # Timing
    delay_days = Integer(
        default=0,
        description="Delay (Days)",
        hint="Days to wait before creating the transfer",
    )

    @Model.validate("action", "route")
    async def validate_action_matches_route_type(self):
        """A supply action belongs on a Supply route, and nowhere else.

        Procurement only ever looks at routes with ``route_type == "Supply"`` (six call
        sites in product/transfer), so a Buy or Manufacture step parked on a Reception or
        Internal route is dead configuration: it reads as set up and is never dispatched.
        The reverse is just as misleading — a Supply route made only of stock moves resolves
        nothing when a product asks it to supply.

        Keyed on the step rather than the route because a route is created before its steps
        exist; validating "a Supply route has a supply step" on Route would fail every
        route at creation time, when it legitimately has none yet.
        """
        if self.action in ("Pull", "Push"):
            return
        await self.fetch_related("route")
        if self.route and self.route.route_type != "Supply":
            raise ValidationError(
                t(
                    "'{action}' is a supply action, so it can only sit on a Supply route. "
                    "'{route}' is a {kind} route — procurement never looks at it, so this "
                    "step would never run.",
                    action=self.action,
                    route=self.route.name,
                    kind=self.route.route_type,
                )
            )

    def describe_action(self):
        """One human sentence for what this step does, for the route preview.

        Pull/Push move stock, so they read as a location arrow. Every other action is a
        SUPPLY action contributed by the module that implements it (Buy, Manufacture,
        Dropship) — those raise a document and move nothing, so printing source and
        destination for them produced "? -> ?": a location arrow for a step that has no
        locations by design. The owning module overrides this to name its document.
        """
        if self.action in ("Pull", "Push"):
            source = self.source_location.complete_name if self.source_location else None
            dest = self.dest_location.complete_name if self.dest_location else None
            if not source or not dest:
                return t(
                    "moves stock, but its {which} location is not set",
                    which=t("source") if not source else t("destination"),
                )
            transfer_type = f" [{self.transfer_type.name}]" if self.transfer_type else ""
            return t(
                "moves stock {source} → {dest}{transfer_type}",
                source=source,
                dest=dest,
                transfer_type=transfer_type,
            )
        if self.action == "Transfer":
            source = self.source_location.complete_name if self.source_location else None
            return (
                t("resupplies from {source}", source=source) if source
                else t("resupplies from another warehouse, but no source location is set")
            )
        return t("raises a {action} order", action=self.action.lower())

    # Behavior flags
    auto_confirm = Boolean(
        default=False,
        description="Auto-Confirm",
        hint="Automatically confirm created transfers",
    )
    propagate_cancel = Boolean(
        default=True,
        description="Propagate Cancel",
        hint="Cancel downstream transfers if this is cancelled",
    )
    propagate_date = Boolean(
        default=True,
        description="Propagate Date",
        hint="Propagate scheduled date to downstream transfers",
    )

    # Controls how transfers from this step are merged into a TransferGroup.
    # Propagate: keep grouping by (route, step, locations, date, contact) — default.
    # Fixed:    merge all transfers from this step into one fixed group regardless
    #           of demand attributes. Useful for batched warehouse pickings.
    # None:     never merge — every transfer is in its own group. Use when
    #           customers want separate shipments per order.
    group_propagation = Selection(
        choices=["Propagate", "Fixed", "None"],
        default="Propagate",
        max_length=20,
        description="Group Propagation",
        hint="How to merge transfers from this step into TransferGroups.",
    )

    # Typed condition fields (preferred — user-discoverable in the UI)
    min_qty = Float(
        default=0.0,
        description="Min Quantity",
        hint="Step applies only when demanded quantity is at least this. 0 means no minimum.",
    )
    max_qty = Float(
        default=0.0,
        description="Max Quantity",
        hint="Step applies only when demanded quantity is at most this. 0 means no maximum.",
    )
    cond_products = ManyToMany(
        "Product",
        through="FkRouteStepProduct",
        related_name="route_steps_included",
        description="Only For Products",
        hint="If set, the step only applies to these products.",
    )
    cond_exclude_products = ManyToMany(
        "Product",
        through="FkRouteStepExcludeProduct",
        related_name="route_steps_excluded",
        description="Exclude Products",
        hint="The step does not apply to these products.",
    )
    cond_product_categories = ManyToMany(
        "ProductCategory",
        through="FkRouteStepProductCategory",
        related_name="route_steps",
        description="Only For Categories",
        hint="If set, only products in these categories trigger this step.",
    )
    cond_product_tags = ManyToMany(
        "ProductTag",
        through="FkRouteStepProductTag",
        related_name="route_steps",
        description="Only For Tags",
        hint="If set, only products with at least one of these tags trigger this step.",
    )
    cond_weekdays = JSON(
        default=[],
        description="Active Weekdays",
        hint="List of ISO weekdays (1=Monday ... 7=Sunday) on which this step is active. Empty = always.",
    )

    async def matches_conditions(self, product=None, contact=None, quantity=None):
        """Check if this step applies given the demand context.

        All non-empty conditions must pass (AND semantics). Empty conditions
        (no products, no categories, no min/max, etc.) mean "no restriction."
        """
        # Quantity thresholds (0 = no constraint)
        if quantity is not None:
            if self.min_qty and quantity < self.min_qty:
                return False
            if self.max_qty and quantity > self.max_qty:
                return False

        await self.fetch_related(
            "cond_products",
            "cond_exclude_products",
            "cond_product_categories",
            "cond_product_tags",
        )

        if product:
            if self.cond_products:
                if not any(p.id == product.id for p in self.cond_products):
                    return False
            if self.cond_exclude_products:
                if any(p.id == product.id for p in self.cond_exclude_products):
                    return False
            if self.cond_product_categories:
                await product.fetch_related("category")
                matched_category = False
                for target in self.cond_product_categories:
                    if product.category and await self._category_matches(product.category, target):
                        matched_category = True
                        break
                if not matched_category:
                    return False
            if self.cond_product_tags:
                await product.fetch_related("tags")
                product_tag_ids = {t.id for t in (product.tags or [])}
                if not any(t.id in product_tag_ids for t in self.cond_product_tags):
                    return False

        # Weekdays (ISO: 1=Mon ... 7=Sun)
        if self.cond_weekdays:
            today_weekday = (await self._company_today()).isoweekday()
            if today_weekday not in self.cond_weekdays:
                return False

        return True

    async def _company_today(self):
        """The day of the warehouse the route serves — what a weekday condition means. A route
        bound to no warehouse runs for the company being acted for."""
        await self.fetch_related("route", "route__warehouse")
        warehouse = self.route.warehouse if self.route else None
        return await company_today(warehouse.company_id if warehouse else None)

    async def _category_matches(self, category, target_category):
        """Check if category matches target or is a child of target.

        Cycle-detected walk up the category hierarchy.
        """
        if category.id == target_category.id:
            return True
        visited = {category.id}
        current = category
        while current.parent:
            await current.fetch_related("parent")
            current = current.parent
            if current.id in visited:
                break
            visited.add(current.id)
            if current.id == target_category.id:
                return True
        return False

    # =========================================================================
    # REACTIVE TRIGGERS
    # =========================================================================
    # These methods consolidate the behavior of the former PushTrigger /
    # PullTrigger models. A RouteStep with trigger="Push" or "Pull" will be
    # picked up by Transfer.action_validate() / action_confirm() and fire
    # automatically when its locations match.

    MAX_CHAIN_DEPTH = 20

    async def check_triggers(cls, transfer, event):
        """Find and fire RouteSteps whose trigger matches `event` and whose
        location matches `transfer`. Returns the list of created transfers.

        event: "Push" — fired after Transfer.action_validate(). Steps match
                          when source_location == transfer.dest_location.
                "Pull" — fired after Transfer.action_confirm(). Steps match
                          when dest_location == transfer.dest_location.
        """
        await transfer.fetch_related("dest_location", "lines", "plans", "warehouse")
        if not transfer.dest_location:
            return []

        # Cycle / runaway-depth protection. Walk origin_transfer chain.
        depth = 0
        visited = {transfer.id}
        current = transfer
        while depth < cls.MAX_CHAIN_DEPTH:
            await current.fetch_related("origin_transfer")
            if not current.origin_transfer:
                break
            if current.origin_transfer.id in visited:
                raise UserError(t("Circular trigger chain detected at transfer {transfer}.", transfer=transfer.name))
            visited.add(current.origin_transfer.id)
            current = current.origin_transfer
            depth += 1
        if depth >= cls.MAX_CHAIN_DEPTH:
            raise UserError(
                t(
                    "{event} trigger chain exceeded max depth ({max_depth}) "
                    "at transfer {transfer}. Check for misconfigured triggers.",
                    event=event,
                    max_depth=cls.MAX_CHAIN_DEPTH,
                    transfer=transfer.name,
                )
            )

        # Match by location: Push fires from source, Pull fires from dest
        location_filter = {}
        if event == "Push":
            location_filter["source_location"] = transfer.dest_location
        else:  # "Pull"
            location_filter["dest_location"] = transfer.dest_location

        steps = (
            await cls.filter(
                trigger=event,
                **location_filter,
            )
            .prefetch_related("route", "source_location", "dest_location", "transfer_type")
            .all()
        )

        created = []
        for step in steps:
            new_transfer = await step._fire_trigger(transfer, event)
            if new_transfer:
                created.append(new_transfer)
        return created

    async def _fire_trigger(self, source_transfer, event):
        """Build the lines this trigger should carry and create the new transfer.

        For Push: carry the validated lines' done quantities forward.
        For Pull: carry the planned (unfulfilled) demand upstream.
        """
        # Build (variant, qty, lot, uom) tuples from the source transfer
        lines_data = []
        if event == "Push":
            await source_transfer.fetch_related("lines")
            for line in source_transfer.lines or []:
                await line.fetch_related("product_variant", "lot", "uom")
                if not line.product_variant:
                    continue
                if not await self._matches_product_variant(line.product_variant):
                    continue
                qty = line.done_qty if line.done_qty > 0 else line.planned_qty
                if qty > 0:
                    lines_data.append(
                        {
                            "product_variant": line.product_variant,
                            "planned_qty": qty,
                            "uom": line.uom,
                            "lot": line.lot,
                            # The ordered wording and the pack travel the route chain with
                            # the goods — every leg is handled by someone who has to read them.
                            "description": line.description,
                            "packaging": line.packaging_id,
                            "packaging_qty": await line.packs_for(qty),
                        }
                    )
        else:  # "Pull"
            await source_transfer.fetch_related("plans")
            for plan in source_transfer.plans or []:
                await plan.fetch_related("product_variant", "lot", "uom")
                if not plan.product_variant or (plan.quantity) <= 0:
                    continue
                if not await self._matches_product_variant(plan.product_variant):
                    continue
                lines_data.append(
                    {
                        "product_variant": plan.product_variant,
                        "planned_qty": plan.quantity,
                        "uom": plan.uom,
                        "lot": plan.lot,
                        "description": plan.description,
                        "packaging": plan.packaging_id,
                        "packaging_qty": await plan.packs_for(plan.quantity),
                    }
                )

        if not lines_data:
            return None

        # Compose a procurement_trace so the resulting transfer is auditable
        trace = {
            "source": f"{event.lower()}_trigger_step",
            "route_step_id": self.id,
            "route_step_name": self.name,
            "route_id": self.route.id if self.route else None,
            "source_transfer_id": source_transfer.id,
            "reason": (
                f"{event} trigger via route step '{self.name}' on "
                f"{('validation' if event == 'Push' else 'confirmation')} of {source_transfer.name}"
            ),
        }

        return await self.create_transfer(
            origin_transfer=source_transfer,
            lines_data=lines_data,
            scheduled_date=source_transfer.scheduled_date,
            merge=True,
            procurement_trace=trace,
        )

    async def _matches_product_variant(self, product_variant):
        """Apply the step's product/category/tag conditions to a single variant.

        Lighter than `matches_conditions` (which expects product, contact, qty
        and is meant for chain resolution). For trigger filtering, we only
        care about the variant's product against the typed condition fields.
        """
        await product_variant.fetch_related("product")
        product = product_variant.product
        if not product:
            return False
        await self.fetch_related(
            "cond_products",
            "cond_exclude_products",
            "cond_product_categories",
            "cond_product_tags",
        )
        if self.cond_products:
            if not any(p.id == product.id for p in self.cond_products):
                return False
        if self.cond_exclude_products:
            if any(p.id == product.id for p in self.cond_exclude_products):
                return False
        if self.cond_product_categories:
            await product.fetch_related("category")
            matched = False
            if product.category:
                for target in self.cond_product_categories:
                    if await self._category_matches(product.category, target):
                        matched = True
                        break
            if not matched:
                return False
        if self.cond_product_tags:
            await product.fetch_related("tags")
            tag_ids = {t.id for t in (product.tags or [])}
            if not any(t.id in tag_ids for t in self.cond_product_tags):
                return False
        return True

    async def create_transfer(
        self,
        origin_transfer=None,
        lines_data=None,
        transfer_group=None,
        scheduled_date=None,
        merge=True,
        procurement_trace=None,
        origin=None,
        source_location_override=None,
        dest_location_override=None,
    ):
        """Create or merge a transfer based on this step configuration.

        `origin` names the source document (SO/MO/replenishment reason) on the created
        transfer. Chained legs normally inherit it from `origin_transfer`, so only the
        head of a chain needs to pass it explicitly.

        The two location overrides let a caller re-point one end of an otherwise
        ordinary leg at a place the route cannot know in advance — the site of the
        particular subcontractor an order was given to. The step still decides the
        shape of the chain (how many hops, which staging areas, transfer type, delays);
        only that one endpoint moves, which is exactly what sending work outside
        changes.
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")

        await self.fetch_related("source_location", "dest_location", "transfer_type", "route")

        # A step with a missing side produces a transfer that reserves stock happily and
        # only fails at Mark Done, by which point its lines are readonly and there is
        # nowhere left to type the location. Refuse at creation, naming the step to fix.
        # (Routes generated from a warehouse preset hit this when the preset was raised to
        # two/three steps while the matching Input/QC/Output/Packing location was missing.)
        source_location = source_location_override or self.source_location
        dest_location = dest_location_override or self.dest_location

        if not source_location or not dest_location:
            raise UserError(
                t(
                    "Route step '{step}' has no {side} location — set it on the step, or "
                    "re-save the warehouse to regenerate its routes.",
                    step=self.name,
                    side=t("source") if not source_location else t("destination"),
                    preposition=t("from") if not source_location else t("to"),
                )
            )

        # Determine scheduled date
        effective_date = scheduled_date
        if not effective_date and origin_transfer and self.propagate_date:
            effective_date = origin_transfer.scheduled_date

        if self.delay_days:
            from datetime import timedelta

            # No date to carry: the leg is due that many days from now (an instant — the
            # scheduled date is a Datetime).
            base_date = effective_date or utc_now()
            effective_date = base_date + timedelta(days=self.delay_days)

        # Create the transfer
        warehouse = None
        if origin_transfer:
            await origin_transfer.fetch_related("warehouse")
            warehouse = origin_transfer.warehouse
        elif self.route:
            await self.route.fetch_related("warehouse")
            warehouse = self.route.warehouse

        transfer_type = self.transfer_type
        if not transfer_type:
            transfer_type = await TransferType.get_internal_transfer_type(warehouse=warehouse)
        if not transfer_type:
            raise UserError("Transfer type not found for route step.")

        transfer = None
        if merge and transfer_group:
            transfer = await Transfer.get_merge_target(
                transfer_type=transfer_type,
                warehouse=warehouse,
                source_location=source_location,
                dest_location=dest_location,
                scheduled_date=effective_date,
                contact=origin_transfer.contact if origin_transfer else None,
                origin_transfer=origin_transfer,
                transfer_group=transfer_group,
                route_step=self,
            )

        if not transfer:
            create_vals = {
                "transfer_type": transfer_type,
                "warehouse": warehouse,
                "source_location": source_location,
                "dest_location": dest_location,
                "scheduled_date": effective_date,
                "origin_transfer": origin_transfer,
                # Carry the true source document (SO/MO/replenishment reason)
                # down the supply chain, exactly like the warehouse-chain leg
                # and backorders do. Without this a pull/push supply transfer
                # loses its origin, and any PO it later raises falls back to
                # showing this transfer's own internal name as "Source".
                "origin": origin or (origin_transfer.origin if origin_transfer else None),
                "chain_state": "Pending" if origin_transfer else None,
                "route": self.route,
                "route_step": self,
                "transfer_group": transfer_group,
            }
            if procurement_trace is None:
                procurement_trace = {
                    "source": "route_chain",
                    "route_id": self.route.id if self.route else None,
                    "route_step_id": self.id,
                    "route_step_name": self.name,
                    "source_transfer_id": origin_transfer.id if origin_transfer else None,
                    "reason": f"Route step '{self.name}' (action={self.action})",
                }
            create_vals["procurement_trace"] = procurement_trace
            transfer = await Transfer.create(**create_vals)

        # Create plans if data provided
        if lines_data:
            for line_data in lines_data:
                # Map TransferLine fields to TransferPlan fields
                plan_data = {**line_data}
                if "planned_qty" in plan_data:
                    plan_data["quantity"] = plan_data.pop("planned_qty")
                await TransferPlan.create(
                    transfer=transfer,
                    **plan_data,
                )

        # Auto-confirm if configured
        if self.auto_confirm:
            await transfer.action_confirm()

        return transfer


# Junction tables for RouteStep typed condition M2Ms
class FkRouteStepProduct(Model):
    _verbose_name = "Route Step Product Link"
    route_step = ManyToOne("RouteStep", related_name="route_step_product_links", on_delete="CASCADE", required=True)
    product = ManyToOne("Product", related_name="product_route_step_links", on_delete="CASCADE", required=True)


class FkRouteStepExcludeProduct(Model):
    _verbose_name = "Route Step Exclude Product Link"
    route_step = ManyToOne(
        "RouteStep", related_name="route_step_exclude_product_links", on_delete="CASCADE", required=True
    )
    product = ManyToOne("Product", related_name="product_route_step_exclude_links", on_delete="CASCADE", required=True)


class FkRouteStepProductCategory(Model):
    _verbose_name = "Route Step Product Category Link"
    route_step = ManyToOne("RouteStep", related_name="route_step_category_links", on_delete="CASCADE", required=True)
    product_category = ManyToOne(
        "ProductCategory", related_name="category_route_step_links", on_delete="CASCADE", required=True
    )


class FkRouteStepProductTag(Model):
    _verbose_name = "Route Step Product Tag Link"
    route_step = ManyToOne("RouteStep", related_name="route_step_tag_links", on_delete="CASCADE", required=True)
    product_tag = ManyToOne("ProductTag", related_name="tag_route_step_links", on_delete="CASCADE", required=True)
