# SPDX-License-Identifier: Apache-2.0
import math
from collections import defaultdict
from datetime import timedelta

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.currency_convert import amount_in

from ._procurement import DEMAND_DRIVEN_TRIGGERS


class ProductInventory(Model):
    """Extend Product model with inventory-specific fields."""

    __inherit__ = "Product"

    # A DECLARATION, not a derivation. The operator states that this product is a bundle;
    # its bill of materials then says what it explodes into.
    #
    # It used to be computed from "does an active Kit BoM exist", which put the intent
    # behind the data: a product wasn't a kit until its first bill was saved, so between
    # creating the SKU and finishing the bill it behaved as an ordinary stocked item — on
    # count sheets, moving stock. Worse in reverse: archiving the bill silently turned the
    # phantom back into a stocked product with no stock levels and no cost layers, and the
    # next order took it negative for reasons nobody could trace to an archived bill.
    #
    # Declared, both drift directions are loud instead of silent: a kit with no active bill
    # raises when something tries to move it, and switching the flag off while a bill is
    # live is refused outright.
    is_kit = Boolean(
        default=False,
        description="Is a Kit",
        hint="A kit is a bundle that explodes into its components whenever it moves. "
        "It is never stocked itself — to stock a pre-assembled bundle, manufacture it "
        "instead. Give it a bill of materials to say what it contains.",
        store=True,
    )

    # Cycle counting. How often a product's stock is counted follows how much it matters:
    # its value moved and how often it is picked. The group is CALCULATED
    # (`classify_for_cycle_counting`), never typed, so it cannot go stale the way a hand-kept
    # one does — and it is not on the product form: nothing there is the user's to fill in.
    # Where it shows is where counting happens (each count line records it, and the
    # overview's accuracy is split by it). Plain names, not the trade's "A/B/C classes".
    count_group = Selection(
        choices=["Top", "Regular", "Slow"],
        default="Slow",
        readonly=True,
        description="Counting Group",
        hint="Calculated weekly from the last 12 months, by the value shipped or consumed and "
        "by how often the product is picked; a product takes the better of the two. Top "
        "products are counted most often.",
    )

    bom_count = Integer(
        default=0,
        description="BoM Count",
        aggregate=Count("boms", filter=Q(active=True)),
        store=False,
    )

    # AVCO is maintained PER VARIANT now (ProductVariant.average_cost); a product has no single
    # average cost because its variants can be received at different prices. Product-level cost
    # reads resolve through the representative variant (see get_cost).

    # The category's costing method, surfaced directly on the product so form `visible:` rules
    # can gate on it client-side (a M2O serializes only {id, name}, so `category__costing_method`
    # isn't available to the renderer — this proxy is).
    costing_method = Selection(
        choices=["Standard", "Average", "FIFO"],
        related_field="category__costing_method",
        store=False,
        readonly=True,
        description="Costing Method",
    )

    # Read-only EFFECTIVE cost for display — resolves by costing method (Standard: the set cost;
    # Average: the maintained average; FIFO: the next unit's cost = oldest unconsumed layer). Not
    # stored, so it is always live. This is what the form shows once the editable seed is hidden.
    current_cost = Monetary(
        default=0.0,
        currency_field="currency",
        description="Cost",
        store=False,
        calculate="calc_current_cost",
        track=False,
        hint=(
            "Effective unit cost.\n"
            "Standard: the set cost.\n"
            "Average: the maintained average.\n"
            "FIFO: the cost of the next unit out (the oldest unconsumed receipt)."
        ),
    )

    # Whether the product's cost is derived from receipts rather than the seed typed here —
    # see ProductVariant.cost_from_receipts, which this reads for the representative variant.
    cost_from_receipts = Boolean(
        store=False,
        calculate="calc_current_cost",
        track=False,
        description="Cost From Receipts",
    )

    @Model.calculate()
    async def calc_current_cost(self):
        for record in self:
            record.current_cost, record.cost_from_receipts = await record._effective_cost()

    # Stock tracking
    tracking = Selection(
        choices=["None", "Lot", "Serial"],
        default="None",
        max_length=20,
        description="Tracking",
        hint="None: No lot tracking.\nLot: Track by lot number.\nSerial: Track unique serial numbers.",
    )
    use_expiration_dates = Boolean(
        default=False,
        description="Expiration Dates",
        hint="Track expiration, manufacturing, alert and removal dates on lots for this product.",
    )
    # Shelf life is what turns the expiration toggle into working behaviour: without a
    # duration to derive from, every lot is born with blank dates and the whole expiry
    # chain downstream (FEFO removal, the expired-lot block, the alert widget) has
    # nothing to read.
    #
    # Removal and alert are expressed as LEAD TIMES BEFORE EXPIRY, not as their own
    # durations from the manufacturing date. That is how the rule is actually stated
    # ("pull it a week before it expires", "warn me a month out"), and it makes the
    # ordering alert >= removal >= 0 structurally true instead of a configuration the
    # user can get backwards.
    shelf_life_days = Integer(
        default=0,
        description="Shelf Life (days)",
        hint="Days from the manufacturing date (or the receipt date, when the "
        "manufacturing date is unknown) until a lot of this product expires. "
        "Leave at 0 to enter expiry dates by hand on each lot.",
    )
    removal_lead_days = Integer(
        default=0,
        description="Remove Before Expiry (days)",
        hint="Pull a lot from stock this many days before it expires. 0 means the "
        "removal date is the expiration date.",
    )
    alert_lead_days = Integer(
        default=0,
        description="Alert Before Expiry (days)",
        hint="Flag a lot as expiring soon this many days before it expires. "
        "Leave at 0 to use the default 30-day warning.",
    )
    # How long a delivered unit is covered. Counted per lot/serial from the day it reached
    # the customer (`Lot.delivered_on`), so it needs tracking to mean anything.
    warranty_months = Integer(
        default=0,
        description="Warranty (months)",
        hint="How long each serial or lot is covered from the day it is delivered to the "
        "customer. Repairs and field service orders for a covered unit are marked Under "
        "Warranty. Leave at 0 for no warranty.",
    )

    @Model.validate("warranty_months")
    async def validate_warranty_months(self):
        if self.warranty_months < 0:
            raise ValidationError(t("The warranty can't be negative — use 0 for none."))

    @Model.validate("shelf_life_days", "removal_lead_days", "alert_lead_days")
    async def validate_shelf_life(self):
        """Shelf life and its lead times must describe a coherent window.

        A negative duration has no meaning, and a lead time longer than the shelf life
        would put the removal or alert date before the goods were even made — a lot
        born already flagged for removal.
        """
        shelf_life = self.shelf_life_days
        removal_lead = self.removal_lead_days
        alert_lead = self.alert_lead_days

        for value, label in (
            (shelf_life, "Shelf Life"),
            (removal_lead, "Remove Before Expiry"),
            (alert_lead, "Alert Before Expiry"),
        ):
            if value < 0:
                raise ValidationError(t("{label} cannot be negative.", label=label))

        if not shelf_life:
            return
        for value, label in (
            (removal_lead, "Remove Before Expiry"),
            (alert_lead, "Alert Before Expiry"),
        ):
            if value > shelf_life:
                raise ValidationError(
                    t(
                        "{label} ({lead} days) cannot exceed the shelf life ({shelf} days) — "
                        "the lot would be flagged before it was made.",
                        label=label,
                        lead=value,
                        shelf=shelf_life,
                    )
                )

    # Procurement trigger
    procurement_trigger = Selection(
        # Base inventory only implements "To Stock" (reorder-rule replenishment).
        # "On Demand" (procure-on-demand) has no base fulfilment — it is contributed
        # via `_selection_add` by the supply modules that can honour it
        # (purchase_inventory → Buy, mrp → Manufacture), mirroring how those modules
        # add "Buy"/"Manufacture" to RouteStep.action. So the choice only appears
        # when something can actually fulfil it.
        choices=["To Stock"],
        # Stated explicitly, NOT left to be derived from `choices`: the width is computed
        # from the choices declared HERE, and every value a supply module contributes has
        # to fit the column that width produced. Derived, the base's longest choice would
        # silently cap what any other module may ever add — "On Demand" (9) does not fit
        # the 8 that "To Stock" yields, and the failure lands at INSERT, far from the
        # `_selection_add` that caused it. Room to spare is the point.
        max_length=20,
        default="To Stock",
        description="Procurement",
        hint=(
            "To Stock: replenish using reorder rules, and serve demand from stock.\n"
            "On Demand: procure when demand appears, using stock already on hand first.\n"
            "To Order: procure for each order specifically, never drawing on stock on hand."
        ),
    )

    # Route overrides (override warehouse defaults for this product)
    reception_route = ManyToOne(
        "Route",
        related_name="products_reception",
        description="Reception Route",
        on_delete="SET NULL",
        hint="Override warehouse reception route for this product.",
        # Route.route_type is exactly Reception/Delivery/Internal/Supply — each override
        # takes its own kind, or the product would move goods the wrong way.
        filter="Q(route_type='Reception')",
    )
    delivery_route = ManyToOne(
        "Route",
        related_name="products_delivery",
        description="Delivery Route",
        on_delete="SET NULL",
        hint="Override warehouse delivery route for this product.",
        filter="Q(route_type='Delivery')",
    )

    # Whether any supply routes exist (for UI visibility)
    has_supply_routes = Boolean(
        default=False,
        description="Has Supply Routes",
        calculate="compute_has_supply_routes",
        store=False,
    )

    # Human-readable summary of Supply route actions assigned to this product.
    # Lets users verify the procurement setup at a glance ("Buy from Acme;
    # else Manufacture") without navigating into the Routes form.
    replenish_methods_summary = Char(
        max_length=255,
        description="Replenish Methods",
        calculate="compute_replenish_methods_summary",
        store=False,
    )

    # Logistics / Shipping
    weight = Float(
        default=0.0,
        precision=3,
        description="Weight",
        hint="Product weight for shipping calculations",
        suffix_field="weight_uom",
    )
    weight_uom = ManyToOne(
        "UoM",
        related_name="products_weight",
        description="Weight UoM",
        on_delete="SET NULL",
        hint="Unit of measure for weight (e.g., kg, lb)",
        # A weight is measured in weight units — offering litres or metres here
        # produces a number that means nothing.
        filter="Q(category__identifier='uom_category_weight')",
    )
    product_length = Float(
        default=0.0,
        precision=2,
        description="Length",
        suffix_field="dimension_uom",
    )
    product_width = Float(
        default=0.0,
        precision=2,
        description="Width",
        suffix_field="dimension_uom",
    )
    product_height = Float(
        default=0.0,
        precision=2,
        description="Height",
        suffix_field="dimension_uom",
    )
    dimension_uom = ManyToOne(
        "UoM",
        related_name="products_dimension",
        description="Dimension UoM",
        on_delete="SET NULL",
        hint="Unit of measure for dimensions (e.g., cm, in)",
        # A dimension is measured in length units.
        filter="Q(category__identifier='uom_category_length')",
    )
    volume = Float(
        default=0.0,
        precision=4,
        description="Volume",
        calculate="compute_volume",
        store=True,
        hint="Computed from length × width × height",
        suffix_field="volume_uom_label",
    )
    volume_uom_label = Char(
        max_length=20,
        description="Volume UoM",
        calculate="compute_volume_uom_label",
        store=False,
    )

    # Stock quantities (computed)
    qty_on_hand = Float(
        default=0.0,
        precision="uom__rounding",
        description="On Hand",
        calculate="compute_stock_quantities",
        store=False,
        suffix_field="uom",
    )
    qty_available = Float(
        default=0.0,
        precision="uom__rounding",
        description="Available",
        calculate="compute_stock_quantities",
        store=False,
        suffix_field="uom",
    )
    qty_incoming = Float(
        default=0.0,
        precision="uom__rounding",
        description="Incoming",
        calculate="compute_stock_quantities",
        store=False,
        suffix_field="uom",
    )
    qty_outgoing = Float(
        default=0.0,
        precision="uom__rounding",
        description="Outgoing",
        calculate="compute_stock_quantities",
        store=False,
        suffix_field="uom",
    )

    @Model.calculate()
    async def compute_has_supply_routes(self):
        Route = get_model("Route")
        count = await Route.filter(
            route_type="Supply",
            applies_to_product=True,
            active=True,
        ).count()
        for record in self:
            record.has_supply_routes = count > 0

    @Model.calculate("routes")
    async def compute_replenish_methods_summary(self):
        """Summarize this product's Supply routes as 'RouteName (Action, Action); ...'."""
        for record in self:
            supply_routes = sorted(
                [r for r in (record.routes or []) if r.route_type == "Supply" and r.active],
                key=lambda r: r.sequence,
            )
            if not supply_routes:
                record.replenish_methods_summary = ""
                continue
            parts = []
            for route in supply_routes:
                await route.fetch_related("steps")
                actions = [s.action for s in (route.steps or []) if s.action in ("Buy", "Manufacture", "Pull", "Push")]
                if actions:
                    parts.append(f"{route.name} ({', '.join(actions)})")
                else:
                    parts.append(route.name)
            record.replenish_methods_summary = "; ".join(parts)

    async def update(cls, records, **vals):
        # Newly declaring a kit carries its own consequence: a kit is never stocked, so
        # the stock settings go with it. Applied only where the caller said nothing about
        # them — an explicit "stocked kit" is a contradiction and still fails validation.
        # Mirrors the `on_is_kit_change` effect, so a form save and an API write agree.
        if vals.get("is_kit"):
            vals.setdefault("track_inventory", False)
            vals.setdefault("allow_negative_stock", False)

        # Flipping `is_kit` is deliberately NOT guarded. It re-purposes every bill the product
        # already has — the same component list means "what this bundle explodes into" on a kit
        # and "what is consumed to build this" on anything else — but that reinterpretation is
        # the mechanism, not damage: a bill carries no kind of its own precisely so the
        # product's declaration can be the single answer (see
        # `Bom.validate_bill_has_somewhere_to_land`). Nothing stored is stranded by the flip.
        #
        # This used to refuse while any active bill existed, advising "archive the bill first"
        # — which an operator could simply do, flip, and unarchive, reaching the identical end
        # state three clicks later. It guarded an inert record and prevented nothing.
        #
        # The bar for refusing here is the one `_assert_no_inflight_pickings` meets below:
        # existing rows would be FALSIFIED, not merely reinterpreted. `is_kit` does not clear
        # it, and neither does the `track_inventory` it force-sets — which carries no guard of
        # its own, so blocking the same outcome via `is_kit` alone would only be inconsistent.
        # Code downstream must therefore read a document's shape from its own rows rather than
        # from this flag; see `SaleOrderLine._reduce_open_delivery`.

        # Changing `tracking` while stock is on hand is a data-integrity operation,
        # not a plain field write: tracked and untracked stock live on different
        # StockLevel keys (lotted vs lot-less) and are not interchangeable in place,
        # so a bare toggle would strand the existing stock (invisible to the other
        # view, still summed into aggregate on-hand). Instead of forcing the user to
        # zero out potentially thousands of lots by hand, reconcile the stock for
        # them through the audited move path — symmetric across Lot/Serial and both
        # directions. Capture each record's prior tracking, block only the one case
        # we cannot migrate (a picking mid-execution), flip the field, then migrate.
        migrations = []
        if "tracking" in vals:
            new_tracking = vals["tracking"]
            for record in records:
                if record.tracking != new_tracking:
                    await record._assert_no_inflight_pickings(new_tracking == "None")
                    migrations.append((record, record.tracking, new_tracking))

        result = await super().update(records, **vals)

        # Migrate AFTER the flip: the reconciliation moves validate lot rules
        # against the new tracking value (e.g. an enable's placeholder-lot move
        # must be seen as a tracked move). A failure here rolls back the whole
        # transaction, including the field flip.
        for record, old_tracking, new_tracking in migrations:
            await record._migrate_tracking(old_tracking, new_tracking)

        # A new standard cost revalues the stock held at it — every variant inheriting the
        # product's cost, in every company holding it (see `CostLayer.restate_standard`).
        if "cost_price" in vals:
            variants = await get_model("ProductVariant").filter(
                product__in=[record.id for record in records]
            ).all()
            await get_model("CostLayer").restate_standard(variants)

        return result

    async def _assert_no_inflight_pickings(self, disabling):
        """Block a tracking change only while a picking is physically mid-execution
        against affected stock (a *Partially Consumed* reservation). Relabelling
        stock that's actively being picked would falsify what was handled, so those
        transfers must be completed or cancelled first. Everything merely reserved
        is carried across automatically by the migration."""
        ProductVariant = get_model("ProductVariant")
        StockReservation = get_model("StockReservation")

        variant_ids = await ProductVariant.filter(product=self).values_list("id", flat=True).all()
        if not variant_ids:
            return

        # Disable touches lotted stock; enable touches lot-less stock — scope the
        # in-flight check to the reservations the migration will actually move.
        filters = Q(product_variant__in=variant_ids, state="Partially Consumed")
        filters &= Q(lot__isnull=False) if disabling else Q(lot__isnull=True)
        stuck = await StockReservation.filter(filters).all()
        if not stuck:
            return

        refs = sorted({r.origin_reference for r in stuck if r.origin_reference})
        raise UserError(
            t_plural(
                "Cannot change tracking for '{name}': a picking is in progress against "
                "{count} reservation{refs}. Complete or cancel those transfers first, "
                "then change tracking.",
                "Cannot change tracking for '{name}': a picking is in progress against "
                "{count} reservations{refs}. Complete or cancel those transfers first, "
                "then change tracking.",
                count=len(stuck),
                name=self.name,
                refs=f" ({summarize_list(refs)})" if refs else "",
            )
        )

    async def _migrate_tracking(self, old_tracking, new_tracking):
        """Reconcile on-hand stock so none is stranded when tracking changes.

        Runs AFTER the field is flipped. Disable (Lot/Serial → None) consolidates
        every lotted level into the lot-less level at the same location (lossless,
        no input needed). Enable (None → Lot/Serial) mints clearly-named placeholder
        lots/serials and moves the existing stock onto them (reversible). All of it
        goes through StockLevel.relabel so ledger, valuation, cost layers and
        reservations stay consistent."""
        if old_tracking == new_tracking:
            return

        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")

        variants = await ProductVariant.filter(product=self).all()
        disabling = new_tracking == "None"

        for variant in variants:
            # The relabel moves validate lot rules against product.tracking. Align
            # the variant's cached product to the just-flipped value so those checks
            # see the new tracking (avoids a stale identity-map copy rejecting a
            # disable's move onto the lot-less level as "requires a lot").
            await variant.fetch_related("product")
            variant.product.tracking = new_tracking

            if disabling:
                levels = (
                    await StockLevel.filter(
                        Q(quantity__gt=0) | Q(quantity__lt=0),
                        product_variant=variant,
                        lot__isnull=False,
                    )
                    .prefetch_related("location", "lot", "owner", "package")
                    .all()
                )
            else:
                levels = (
                    await StockLevel.filter(
                        Q(quantity__gt=0) | Q(quantity__lt=0),
                        product_variant=variant,
                        lot__isnull=True,
                    )
                    .prefetch_related("location", "owner", "package")
                    .all()
                )

            for level in levels:
                qty = level.quantity
                if not qty:
                    continue
                location = level.location
                owner = level.owner
                package = level.package

                if disabling:
                    await StockLevel.relabel(
                        product_variant=variant,
                        location=location,
                        from_lot=level.lot,
                        to_lot=None,
                        quantity=qty,
                        owner=owner,
                        package=package,
                        origin=t("Tracking disabled"),
                    )
                elif new_tracking == "Serial":
                    await self._migrate_level_to_serials(variant, level, qty, location, owner, package)
                else:  # → Lot
                    new_lot = await self._make_conversion_lot(variant, serial=False)
                    await StockLevel.relabel(
                        product_variant=variant,
                        location=location,
                        from_lot=None,
                        to_lot=new_lot,
                        quantity=qty,
                        owner=owner,
                        package=package,
                        origin=t("Tracking enabled"),
                    )

            # The rows on the *other* side are now dead keys — a tracked product can
            # never hold lot-less stock again (nor an untracked one lotted stock). The
            # relabels above emptied the ones that held stock, and a level that was
            # already empty was skipped entirely; either way an empty row survives and
            # shows up on Stock Levels as a 0 / 0 / 0 ghost line. Drop them.
            await StockLevel.prune_dead_levels(variant, lotted=disabling)

    async def _migrate_level_to_serials(self, variant, level, qty, location, owner, package):
        """Enable Serial: split a lot-less level into one generated serial per unit.
        Serials are integral, so the on-hand must be a whole positive count. A
        reserved qty-N line can't survive as N single-unit serials, so its
        reservations are released and the delivery re-reserves specific serials."""
        StockLevel = get_model("StockLevel")

        if qty <= 0 or qty != int(qty):
            raise UserError(
                t(
                    "Cannot enable serial tracking for '{name}': {qty} on hand at '{loc}' "
                    "is not a whole positive number of units to serialize. Correct the stock first.",
                    name=self.name,
                    qty=f"{qty:g}",
                    loc=location.complete_name or location.name,
                )
            )

        await StockLevel._release_level_reservations(level)

        for _ in range(int(qty)):
            serial = await self._make_conversion_lot(variant, serial=True)
            await StockLevel.relabel(
                product_variant=variant,
                location=location,
                from_lot=None,
                to_lot=serial,
                quantity=1,
                owner=owner,
                package=package,
                origin=t("Tracking enabled (serial)"),
            )

    async def _make_conversion_lot(self, variant, serial=False):
        """Mint a placeholder lot/serial for stock that predates tracking, named so
        it's recognisable as an auto-conversion and unique per product."""
        Lot = get_model("Lot")
        company = await get_user_company(self)
        base = f"CONV-{self.id}"
        seq = await Lot.filter(product=self, name__startswith=base).count()
        name = f"{base}-{seq + 1:04d}"
        while await Lot.filter(product=self, name=name).first():
            seq += 1
            name = f"{base}-{seq + 1:04d}"
        return await Lot.create(
            name=name,
            product=self,
            company=company,
            lot_type="Serial" if serial else "Lot",
        )

    async def resolve_supply_route(cls, action):
        """The Supply route a user may pick on a product whose steps perform ``action``.

        Resolved by *meaning*, never by a pinned identifier: the first active,
        product-applicable Supply route carrying a step with that action, by (sequence,
        id). Archive the shipped one and stand up your own and yours is picked instead.
        Returns ``None`` when nothing can perform the action — which is the normal state
        until the module that implements it is installed.
        """
        Route = get_model("Route")
        return (
            await Route.filter(
                route_type="Supply",
                applies_to_product=True,
                active=True,
                steps__action__eq=action,
            )
            .order_by("sequence ASC", "id ASC")
            .first()
        )

    async def backfill_supply_route(cls, route, products):
        """Give ``route`` to those ``products`` that carry no Supply route at all.

        A product's supply route arrives as a create-time default declared by the bridge
        that can honour it (Buy with purchasing, Manufacture with manufacturing), so every
        product that predates that bridge's install has none — the whole catalogue of a
        database where Purchase or Manufacturing was added later, and every demo product,
        since demo data loads with the app that owns the product rather than with the
        supply bridge. Left alone they read as "no supply method assigned" the first time
        anything asks them to be procured. This is the catch-up, run from a supply
        bridge's install hook.

        Deliberately conservative in two ways. It fills only a product with NO Supply
        route whatsoever — any route at all, archived included, counts as a decision
        somebody made, and this never adds a second one beside it. (Carrying both Buy and
        Manufacture is a supported state, with Buy winning on priority, but that
        combination is assembled on the product form, not guessed here.) And a kit is
        skipped: the bundle is never bought or made, only exploded into components that
        are supplied on their own.

        Returns how many products were linked.
        """
        candidates = [product for product in products if not product.is_kit]
        if not route or not candidates:
            return 0

        await RecordList(candidates).fetch_related("routes")
        needing = [
            product
            for product in candidates
            if not any(r.route_type == "Supply" for r in (product.routes or []))
        ]
        for product in needing:
            await product.update(routes=[["link", [route.id]]])
        return len(needing)

    @Model.validate("procurement_trigger", "routes")
    async def validate_on_order_supply_route(self):
        """A demand-driven trigger requires a Supply route with an *actionable* step, so that
        demand actually procures something. A Supply route whose only steps are
        Pull/Push (base inventory's routing no-ops) resolves to nothing at SO
        confirm — an inert config — so it is rejected here at save time rather
        than silently failing to procure.

        Base checks only that a step exists whose action is not one of its own
        no-op actions (Pull/Push); the procuring actions — Buy (purchase_inventory),
        Manufacture (mrp), Dropship (sale_purchase), Subcontract, … — are added to
        RouteStep.action by their modules, so this stays module-agnostic and needs
        no enumeration. (The demand-driven choices are themselves only offered once such
        a module is installed, being contributed via `_selection_add`.)

        Applies to every demand-driven trigger: "To Order" procures the same way, it just
        declines to net against stock, so a route that cannot procure leaves it equally
        stranded.

        A kit is exempt because the bundle itself is never bought or made: it explodes into
        its components at delivery, and they are what gets supplied. Requiring a procuring
        Supply route on it would demand config for a purchase or manufacture that never
        happens (and its Procurement is hidden on the form for the same reason — supply is
        decided per component, or by an explicit choice on the sale line)."""
        if self.procurement_trigger not in DEMAND_DRIVEN_TRIGGERS:
            return
        if self.is_kit:
            return
        await self.fetch_related("routes")
        non_procuring = {"Pull", "Push"}
        has_actionable_supply = False
        for route in self.routes or []:
            if route.route_type != "Supply" or not route.active:
                continue
            await route.fetch_related("steps")
            if any(step.action and step.action not in non_procuring for step in (route.steps or [])):
                has_actionable_supply = True
                break
        if not has_actionable_supply:
            raise UserError(
                t(
                    "'{name}' is set to '{trigger}' but has no Supply route that can procure "
                    "it — add one on the Inventory tab, or set Procurement to 'To Stock'.",
                    name=self.name,
                    trigger=self.procurement_trigger,
                )
            )

    @Model.calculate("dimension_uom")
    async def compute_volume_uom_label(self):
        for record in self:
            if record.dimension_uom:
                record.volume_uom_label = f"{record.dimension_uom.name}³"
            else:
                record.volume_uom_label = ""

    @Model.calculate("product_length", "product_width", "product_height")
    async def compute_volume(self):
        for record in self:
            if record.product_length and record.product_width and record.product_height:
                record.volume = record.product_length * record.product_width * record.product_height
            else:
                record.volume = 0

    async def create(cls, records):
        """Let the kit declaration win over `track_inventory`'s default, not fight it.

        `track_inventory` defaults to True, so declaring a kit and saying nothing else
        would otherwise trip the "a kit cannot be stocked" validation on a value the
        caller never asked for — including a user simply ticking the box on a new
        product form.

        The distinction that keeps this honest is whether the caller *said* anything:
        a payload that omits `track_inventory` gets the consequence of its own
        declaration applied; one that explicitly asks for a stocked kit still raises,
        because that is a contradiction rather than an unstated default.
        """
        for record in records:
            if isinstance(record, dict) and record.get("is_kit"):
                record.setdefault("track_inventory", False)
                record.setdefault("allow_negative_stock", False)
        return await super().create(records)

    @Model.ui_effect("is_kit")
    async def on_is_kit_change(self):
        """Marking a product a kit clears the stock settings it can no longer have.

        A kit is never stocked, so `track_inventory` and `allow_negative_stock` stop
        describing anything the moment the flag goes on. Clearing them here (and hiding
        them on the form) keeps the record honest rather than leaving stale values behind
        for a later reader to trust. The paired validation enforces the same thing for
        writes that never touch a form.
        """
        if self.is_kit:
            self.track_inventory = False
            self.allow_negative_stock = False

    @Model.validate("is_kit", "track_inventory")
    async def validate_kit_is_not_stocked(self):
        """A kit cannot be stock-tracked — the bundle holds no stock, its components do."""
        if self.is_kit and self.track_inventory:
            raise ValidationError(
                t(
                    "'{name}' is a kit, so it cannot track inventory. To stock a "
                    "pre-assembled bundle, manufacture it rather than marking it a kit.",
                    name=self.name,
                )
            )

    async def compute_stock_quantities(self):
        """
        Compute stock quantities by aggregating from all active variants' stock levels.
        Stock is tracked at variant level, so we sum across variants.

        For kit products, computes virtual stock based on component availability:
        qty = floor(min(component_available / component_kit_qty)) across all components.

        This method uses efficient database aggregation instead of loading all stock levels.
        """
        env = env_ctx.get()
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        TransferLine = get_model("TransferLine")
        TransferPlan = get_model("TransferPlan")
        StockReservation = get_model("StockReservation")

        for record in self:
            if record.is_kit:
                await record._compute_kit_stock_quantities()
                continue

            # Get all active variant IDs for this product
            variant_ids = await ProductVariant.filter(product=record, active=True).values_list("id", flat=True).all()

            if not variant_ids:
                record.qty_on_hand = 0
                record.qty_available = 0
                record.qty_incoming = 0
                record.qty_outgoing = 0
                continue

            # Use database aggregation for on-hand quantity
            total_on_hand = await StockLevel.physical(product_variant__in=variant_ids).sum("quantity") or 0

            # Query StockReservation directly (reserved_quantity is computed, not stored)
            reserved_total = (
                await StockReservation.filter(
                    product_variant__in=variant_ids, state__in=["Reserved", "Partially Consumed"]
                ).sum("quantity")
                or 0
            )

            consumed_total = (
                await StockReservation.filter(
                    product_variant__in=variant_ids, state__in=["Reserved", "Partially Consumed"]
                ).sum("quantity_consumed")
                or 0
            )

            total_reserved = reserved_total - consumed_total

            record.qty_on_hand = total_on_hand
            record.qty_available = total_on_hand - total_reserved

            # Compute incoming/outgoing from pending transfers. Demand lives on the
            # TransferPlan: an outbound plan that can't reserve stock stays pending with no
            # TransferLine yet (see TransferPlan.explode), so counting lines would silently
            # drop it. Aggregate plan demand and net out what lines have already completed.
            finished_states = await get_model("Transfer").finished_states()

            # Incoming: transfers TO any location (receipts, internal in)
            incoming_demand = (
                await TransferPlan.filter(
                    product_variant__in=variant_ids,
                    transfer__state__nin=finished_states,
                    transfer__transfer_type__move_type__in=["Receipt", "Internal"],
                ).sum("quantity")
                or 0
            )

            incoming_done = (
                await TransferLine.filter(
                    product_variant__in=variant_ids,
                    transfer__state__nin=finished_states,
                    transfer__transfer_type__move_type__in=["Receipt", "Internal"],
                ).sum("done_qty")
                or 0
            )

            record.qty_incoming = incoming_demand - incoming_done

            # Outgoing: transfers FROM any location (deliveries, internal out)
            outgoing_demand = (
                await TransferPlan.filter(
                    product_variant__in=variant_ids,
                    transfer__state__nin=finished_states,
                    transfer__transfer_type__move_type__in=["Delivery", "Internal"],
                ).sum("quantity")
                or 0
            )

            outgoing_done = (
                await TransferLine.filter(
                    product_variant__in=variant_ids,
                    transfer__state__nin=finished_states,
                    transfer__transfer_type__move_type__in=["Delivery", "Internal"],
                ).sum("done_qty")
                or 0
            )

            record.qty_outgoing = outgoing_demand - outgoing_done

    async def _compute_kit_stock_quantities(self):
        """Virtual stock for a kit product: the sum of what each of its variants' bills can
        make up, the same way a stocked product's figure is the sum of its variants'.

        It used to explode whichever active bill came first — a variant's bill speaking for
        the whole product, or a product-level bill read without knowing which variant.
        """
        ProductVariant = get_model("ProductVariant")
        on_hand = available = 0
        for variant in await ProductVariant.filter(product=self.id).all():
            variant_on_hand, variant_available = await variant.kit_quantities()
            on_hand += variant_on_hand
            available += variant_available
        self.qty_on_hand = on_hand
        self.qty_available = available
        self.qty_incoming = 0
        self.qty_outgoing = 0

    async def action_view_boms(self):
        """Open list of BOMs for this product."""
        return await get_action(
            identifier="bom_action",
            global_filter=f"Q(product__id__eq={self.id})",
        )

    async def get_costing_method(self):
        """Get the costing method from the product's category."""
        await self.fetch_related("category")
        if self.category:
            return self.category.costing_method or "Standard"
        return "Standard"

    async def get_cost(self):
        """Product-level effective cost. Cost is maintained PER VARIANT (each variant has its
        own seed `cost_price` and its own `average_cost`/layers), so this resolves the
        representative (first active) variant's cost. Callers that already hold a specific
        variant should call `variant.get_cost_price()` directly.
        """
        cost, _from_receipts = await self._effective_cost()
        return cost

    async def _effective_cost(self):
        """(cost, from_receipts) for the representative variant — see `get_cost`."""
        costing_method = await self.get_costing_method()
        if costing_method == "Standard":
            return self.cost_price, False

        ProductVariant = get_model("ProductVariant")
        variant = await ProductVariant.filter(product=self, active=True).order_by("id ASC").first()
        if variant:
            return await variant._effective_cost()
        return self.cost_price, False


    async def action_view_stock(self):
        """View stock levels for this product's variants."""
        env = env_ctx.get()
        ProductVariant = get_model("ProductVariant")

        # Get all variant IDs for this product
        variant_ids = await ProductVariant.filter(product=self, active=True).values_list("id", flat=True).all()

        if not variant_ids:
            return await get_action(identifier="stock_level_action")

        # Filter stock levels by product variants
        ids_str = ",".join(str(id) for id in variant_ids)
        return await get_action(
            identifier="stock_level_action",
            global_filter=f"Q(product_variant__id__in=[{ids_str}])",
        )

    async def action_adjust_quantity(self):
        """Open the quick stock adjustment wizard for this product's sole variant.

        Only exposed for single-variant products (see the form button's
        ``visible``). Multi-variant products are adjusted from the variant form,
        where the target variant is unambiguous.
        """
        ProductVariant = get_model("ProductVariant")
        variant = await ProductVariant.filter(product=self, active=True).first()
        if not variant:
            raise UserError("This product has no active variant to adjust.")
        return {
            "type": "wizard",
            "model": "AdjustQuantityWizard",
            "title": t("Adjust Quantity"),
            "ctx": {
                "active_id": variant.id,
                "default_product_variant": variant.id,
            },
        }

    async def action_view_incoming(self):
        """View pending incoming transfers for this product."""
        return await self._action_view_pending_transfers(["Receipt", "Internal"])

    async def action_view_outgoing(self):
        """View pending outgoing transfers for this product."""
        return await self._action_view_pending_transfers(["Delivery", "Internal"])

    async def _action_view_pending_transfers(self, move_types):
        """Open the transfers behind the Incoming / Outgoing counts on the form.

        Resolved by the same `Transfer.pending_for_variants` the counts are derived
        from, so the number on the button and the rows behind it can't disagree.
        """
        ProductVariant = get_model("ProductVariant")
        Transfer = get_model("Transfer")

        variant_ids = await ProductVariant.filter(product=self, active=True).values_list("id", flat=True).all()
        transfer_ids = await Transfer.pending_for_variants(variant_ids, move_types)

        if not transfer_ids:
            return await get_action(identifier="transfer_action", global_filter="Q(id__eq=-1)")

        return await get_action(
            identifier="transfer_action",
            global_filter=f"Q(id__in={list(transfer_ids)})",
        )


    async def classify_for_cycle_counting(cls):
        """Put every stocked product in its counting group, from the last 12 months.

        Two rankings, and a product takes the better group of the two:

        - **Value** — stock leaving a shelf for a customer or for production, at the cost the
          move carried. Expensive mistakes are found sooner.
        - **Picks** — how many times it left a shelf. A product handled often is where
          miscounts and misplacements happen, and this ranking needs no costs at all, so a
          business that never entered them still gets a real one.

        In each, the products making up the first 80% of the total are Top, the next 15%
        Regular, the rest Slow — including products nothing consumed. Less than a year of
        history is ranked on what there is. Each company's moves are in its own currency, so
        values are put in one currency first; the ranking only needs them comparable.
        """
        if not await get_model("Configuration").get_config("inventory_cycle_counting"):
            return
        TransferMove = get_model("TransferMove")
        since = utc_now() - timedelta(days=365)
        with elevate():
            rows = await TransferMove.filter(
                move_date__gte=since,
                location_from__location_type="Storage",
                location_to__location_type__in=["Customer", "Production"],
            ).order_by().annotate(value=Sum("total_cost"), picks=Count("id")).group_by(
                "product_variant__product__id", "currency__id",
            ).all()
            by_currency = defaultdict(float)
            for row in rows:
                by_currency[row["currency__id"]] += abs(row["value"] or 0)
            target = max(by_currency, key=by_currency.get) if by_currency else None
            value, picks = defaultdict(float), defaultdict(int)
            for row in rows:
                product_id = row["product_variant__product__id"]
                amount = abs(row["value"] or 0)
                if row["currency__id"] != target and amount:
                    amount = await amount_in(amount, row["currency__id"], target, required=False)
                value[product_id] += amount or 0
                picks[product_id] += row["picks"] or 0

            def ranked(measure):
                groups, running = {}, 0.0
                total = sum(measure.values())
                for product_id, amount in sorted(measure.items(), key=lambda item: (-item[1], item[0])):
                    if amount <= 0 or not total:
                        break
                    share_before = running / total
                    running += amount
                    if share_before < 0.80:
                        groups[product_id] = "Top"
                    elif share_before < 0.95:
                        groups[product_id] = "Regular"
                return groups

            order = ["Top", "Regular", "Slow"]
            by_value, by_picks = ranked(value), ranked(picks)
            members = {"Top": [], "Regular": []}
            for product_id in set(by_value) | set(by_picks):
                better = min(by_value.get(product_id, "Slow"), by_picks.get(product_id, "Slow"), key=order.index)
                if better in members:
                    members[better].append(product_id)
            ranked_ids = members["Top"] + members["Regular"]
            await cls.filter(
                track_inventory=True, id__nin=ranked_ids or [0], count_group__neq="Slow",
            ).update(count_group="Slow")
            for name, ids in members.items():
                if ids:
                    await cls.filter(id__in=ids, count_group__neq=name).update(count_group=name)
