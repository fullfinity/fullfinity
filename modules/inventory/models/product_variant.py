# SPDX-License-Identifier: Apache-2.0
import math

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx, name_search_ctx
from fullfinity.engine.action_builder import get_action


class ProductVariantInventory(Model):
    """
    Extend core ProductVariant with inventory-specific fields.
    Stock is tracked at the variant level using StockLevels.
    """

    __inherit__ = "ProductVariant"

    async def name_search(cls, term=None, limit=5, filters=None, operator="icontains"):
        # A product picker that names a transfer (`ctx: {transfer_products: "[transfer]"}`,
        # a scrap raised on one) offers only what that transfer moves. Every other variant
        # picker sends no such ctx.
        transfer_id = name_search_ctx.get().get("transfer_products")
        if isinstance(transfer_id, dict):
            transfer_id = transfer_id.get("id")
        if transfer_id:
            transfer = await get_model("Transfer").filter(id=transfer_id).first()
            scope = Q(id__in=sorted(await transfer.product_variant_ids() if transfer else set()))
            filters = (filters & scope) if filters is not None else scope
        return await super().name_search(term=term, limit=limit, filters=filters, operator=operator)

    # There is deliberately NO stored average-cost field. The Average cost is derived from this
    # variant's own CostLayers on read (like FIFO reads a single layer) — the layers are the one
    # source of truth, so nothing to maintain or let drift. `current_cost` surfaces the derived
    # value read-only for all three methods.

    # Costing method surfaced directly so form `visible:` rules gate on it client-side (see the
    # note on Product.costing_method).
    costing_method = Selection(
        choices=["Standard", "Average", "FIFO"],
        related_field="product__category__costing_method",
        store=False,
        readonly=True,
        description="Costing Method",
    )

    # Read-only EFFECTIVE cost for display — the per-variant analogue of Product.current_cost.
    # Not stored, so it is always live (under FIFO it tracks the next-out layer as stock moves).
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

    # Whether the cost is DERIVED from receipts (an Average/FIFO variant whose layers answer
    # it) rather than the seed typed on the form. The form shows the editable seed exactly
    # while it is the answer, and the read-only derived cost once receipts take over — keyed
    # on what get_cost_price actually used, not on whether a seed happens to be non-zero (a
    # product received without a seed showed an editable 0 forever and never its real cost).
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

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        # A variant's own cost is its standard under Standard costing: writing one revalues
        # the stock held at it (see `CostLayer.restate_standard`).
        if "cost" in vals:
            await get_model("CostLayer").restate_standard(list(records))
        return result

    @Model.ui_effect("is_kit")
    async def on_is_kit_change(self):
        """Mirror of `Product.on_is_kit_change`, because this form is edited in its own right.

        The variant form is a peer editing surface — it is what opens from a sales order line,
        a receipt, the register — so ticking Is a Kit here has to behave exactly as it does on
        the template: clear the stock settings a kit cannot have, on screen, before saving.
        Without it the form would send a stocked kit and the write would be refused by
        validation, with the user having seen nothing.

        These fields all mirror the template and propagate back on save, so clearing them here
        clears them on the product.
        """
        if self.is_kit:
            self.track_inventory = False
            self.allow_negative_stock = False

    @Model.ui_effect("track_inventory")
    async def on_track_inventory_change(self):
        """Mirror of `Product.on_track_inventory_change` — same reason as above.

        Allow Negative Stock is meaningless once stock isn't tracked, and the template form has
        cleared it on this change for as long as it has existed. The variant form did not, so
        the same edit produced different data depending on which form the user happened to open.
        """
        if not self.track_inventory:
            self.allow_negative_stock = False

    async def get_cost_price(self):
        """Effective unit cost, resolved by the product's costing method (inventory-aware).

        - Standard: the base seed (variant `cost`, else product cost_price).
        - Average:  the weighted average of this variant's layers (Σcost/Σqty), else the seed.
        - FIFO:     the oldest unconsumed layer's unit cost, else the seed.

        Average and FIFO both derive from the layers on read — no stored/maintained cost.

        Both are answered for ONE company — the one being acted for (`env.company_id`; the
        cost engine acts for the company of the move it values), read through `as_company` so
        its own layers and any company-less ones count and no other company's do. Each
        company keeps its own books: another company's purchases must not move this one's
        average, and the answer must not depend on which companies the reader happens to
        have selected.
        """
        cost, _from_receipts = await self._effective_cost()
        return cost

    async def _effective_cost(self):
        """(cost, from_receipts): the effective unit cost, and whether the cost layers answered
        it (True) or it fell back to the seed (False). The one resolution behind both
        `get_cost_price` and the form's choice of which cost field to show."""
        await self.fetch_related("product", "product__category")
        seed = await self.seed_cost()
        category = self.product.category if self.product else None
        method = (category.costing_method if category else "Standard") or "Standard"

        if method == "Standard":
            return seed, False
        if method == "Average":
            computed = await self._compute_average_from_layers()
            return (computed, True) if computed is not None else (seed, False)
        # FIFO — oldest unconsumed layer for this variant
        CostLayer = get_model("CostLayer")
        company_id = env_ctx.get().company_id
        with as_company(company_id):
            oldest = (
                await CostLayer.filter(product_variant=self, remaining_qty__gt=0)
                .order_by("valuation_date ASC", "id ASC")
                .first()
            )
        return (oldest.unit_cost, True) if oldest else (seed, False)

    async def _compute_average_from_layers(self):
        """Weighted average across THIS variant's layers in the acting company:
        Σ(total_cost)/Σ(quantity).

        Outgoing layers carry negative quantity at cost-at-consumption, so it nets out. Returns
        None when the variant has no layers (caller falls back to the seed cost). Casts to float
        — total_cost is a Monetary (Decimal), quantity a Float; mixing them raises.
        """
        CostLayer = get_model("CostLayer")
        company_id = env_ctx.get().company_id
        with as_company(company_id):
            rows = await CostLayer.filter(product_variant=self).values_list(
                "total_cost", "quantity"
            ).all()
        if not rows:
            return None
        total_cost = sum(float(r[0] or 0) for r in rows)
        total_qty = sum(float(r[1] or 0) for r in rows)
        if total_qty == 0:
            return None
        return round(total_cost / total_qty, 4)

    # Stock quantities (per variant)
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

    # Inventory fields from product template (via related_field). A mirror carries the
    # template field's `hint` too — the variant form is where a stock user actually works,
    # and a setting whose explanation only exists on the template is one they cannot read.
    tracking = Selection(
        choices=["None", "Lot", "Serial"],
        description="Tracking",
        hint="None: No lot tracking.\nLot: Track by lot number.\nSerial: Track unique serial numbers.",
        related_field="product__tracking",
        store=False,
        readonly=False,
    )

    use_expiration_dates = Boolean(
        default=False,
        description="Expiration Dates",
        hint="Track expiration, manufacturing, alert and removal dates on lots for this product.",
        related_field="product__use_expiration_dates",
        store=False,
        readonly=False,
    )

    shelf_life_days = Integer(
        default=0,
        description="Shelf Life (days)",
        hint="Days from the manufacturing date (or the receipt date, when the "
        "manufacturing date is unknown) until a lot of this product expires. "
        "Leave at 0 to enter expiry dates by hand on each lot.",
        related_field="product__shelf_life_days",
        store=False,
        readonly=False,
    )
    removal_lead_days = Integer(
        default=0,
        description="Remove Before Expiry (days)",
        hint="Pull a lot from stock this many days before it expires. 0 means the "
        "removal date is the expiration date.",
        related_field="product__removal_lead_days",
        store=False,
        readonly=False,
    )
    alert_lead_days = Integer(
        default=0,
        description="Alert Before Expiry (days)",
        hint="Flag a lot as expiring soon this many days before it expires. "
        "Leave at 0 to use the default 30-day warning.",
        related_field="product__alert_lead_days",
        store=False,
        readonly=False,
    )
    warranty_months = Integer(
        default=0,
        description="Warranty (months)",
        hint="How long each serial or lot is covered from the day it is delivered to the "
        "customer. Repairs and field service orders for a covered unit are marked Under "
        "Warranty. Leave at 0 for no warranty.",
        related_field="product__warranty_months",
        store=False,
        readonly=False,
    )

    procurement_trigger = Selection(
        # Mirrors Product.procurement_trigger — "On Demand" is added by the supply
        # modules via `_selection_add` on both Product and ProductVariant.
        choices=["To Stock"],
        # Same width as the template's field, and stated for the same reason: the base's
        # longest choice must not cap what a supply module may contribute.
        max_length=20,
        description="Procurement",
        hint=(
            "To Stock: replenish using reorder rules, and serve demand from stock.\n"
            "On Demand: procure when demand appears, using stock already on hand first.\n"
            "To Order: procure for each order specifically, never drawing on stock on hand."
        ),
        related_field="product__procurement_trigger",
        store=False,
        readonly=False,
    )

    # Logistics fields from product template
    weight_uom = ManyToOne(
        "UoM",
        related_name="product_variants_weight",
        description="Weight UoM",
        hint="Unit of measure for weight (e.g., kg, lb)",
        on_delete="SET NULL",
        filter="Q(category__identifier='uom_category_weight')",
        related_field="product__weight_uom",
        store=False,
        readonly=False,
    )
    product_length = Float(
        description="Length",
        related_field="product__product_length",
        store=False,
        readonly=False,
    )
    product_width = Float(
        description="Width",
        related_field="product__product_width",
        store=False,
        readonly=False,
    )
    product_height = Float(
        description="Height",
        related_field="product__product_height",
        store=False,
        readonly=False,
    )
    dimension_uom = ManyToOne(
        "UoM",
        related_name="product_variants_dimension",
        description="Dimension UoM",
        hint="Unit of measure for dimensions (e.g., cm, in)",
        on_delete="SET NULL",
        filter="Q(category__identifier='uom_category_length')",
        related_field="product__dimension_uom",
        store=False,
        readonly=False,
    )

    # Supply routes from product template (M2M via FkProductRoute)
    routes = ManyToMany(
        "Route",
        related_name="product_variants_routes",
        description="Supply Method",
        hint="How this product is supplied when it needs replenishing — bought from a "
        "vendor, dropshipped straight to the customer, or manufactured. Tick every "
        "method that applies; the routes are tried in their own order.",
        related_field="product__routes",
        store=False,
        readonly=False,
    )

    # This variant's own BoM count (see compute_bom_count) — deliberately NOT the template's
    # bom_count, which counts every variant's.
    bom_count = Integer(
        default=0,
        description="BoM Count",
        calculate="compute_bom_count",
        store=False,
    )

    # Kit-ness is the template's (it follows from the product having a BoM), and the variant
    # form's quantity buttons gate on it exactly as the template form's do — a kit explodes
    # into components rather than being stocked itself. Read-only: it is computed, not set.
    # Writable, and `readonly=False` has to be explicit: a `related_field` defaults to
    # read-only, which would make this the one mirrored flag on the variant that cannot be
    # set — beside Track Inventory, Allow Negative Stock, Can be Sold and Can be Purchased, which
    # are all writable and propagate back. The variant form is a peer editing surface (it is
    # what opens from a sales order line, a receipt, the register), so a field that is
    # editable on the template has to be editable here and write through.
    #
    # Kit-ness is a property of the template, so the write-back lands on the product and
    # every variant of it follows — which is correct: there is no such thing as one variant
    # of a product being a bundle and another not.
    is_kit = Boolean(
        default=False,
        description="Is a Kit",
        hint="A kit is a bundle that explodes into its components whenever it moves. It is "
        "never stocked itself. Set here or on the product — it applies to every variant.",
        related_field="product__is_kit",
        store=False,
        readonly=False,
    )

    # Whether any supply routes exist (for UI visibility)
    has_supply_routes = Boolean(
        default=False,
        description="Has Supply Routes",
        related_field="product__has_supply_routes",
        store=False,
    )

    # Human-readable summary of the template's Supply route actions
    replenish_methods_summary = Char(
        max_length=255,
        description="Replenish Methods",
        related_field="product__replenish_methods_summary",
        store=False,
    )

    # Packaging from product template (O2M via ProductPackaging)
    packagings = OneToMany(
        "ProductPackaging",
        related_name="product",
        description="Packaging",
        related_field="product__packagings",
        store=False,
        readonly=False,
    )

    # Route fields from product template
    reception_route = ManyToOne(
        "Route",
        related_name="product_variants_reception",
        description="Reception Route",
        hint="Override warehouse reception route for this product.",
        on_delete="SET NULL",
        related_field="product__reception_route",
        store=False,
        readonly=False,
        # Mirrors the product's field, and so does its scope — see Product.reception_route.
        filter="Q(route_type='Reception')",
    )
    delivery_route = ManyToOne(
        "Route",
        related_name="product_variants_delivery",
        description="Delivery Route",
        hint="Override warehouse delivery route for this product.",
        on_delete="SET NULL",
        related_field="product__delivery_route",
        store=False,
        readonly=False,
        filter="Q(route_type='Delivery')",
    )

    async def compute_stock_quantities(self):
        """Compute stock quantities from stock levels for this variant.

        Uses database aggregation instead of loading all stock levels to avoid
        N+1 query performance issues and memory overhead.

        For kit product variants, computes virtual stock from component availability.
        """
        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")
        TransferLine = get_model("TransferLine")
        TransferPlan = get_model("TransferPlan")

        await self.fetch_related("product")
        # A kit's stock is its components' — a different question, answered per record.
        plain = [record for record in self if record.id and not (record.product and record.product.is_kit)]
        for record in self:
            if record.product and record.product.is_kit:
                await record._compute_kit_variant_stock()
        if not plain:
            return

        # Six aggregates for the WHOLE page, not six per variant. Each is a grouped
        # query over the page's ids: a list of variants, or the products behind a
        # document's lines, used to cost six round trips per row.
        ids = [record.id for record in plain]
        finished_states = await get_model("Transfer").finished_states()

        on_hand_rows = await (
            StockLevel.physical(product_variant__in=ids)
            .order_by()
            .annotate(on_hand=Sum("quantity"))
            .group_by("product_variant__id")
            .all()
        )
        # Reserved and consumed come off the same rows, so they are one query.
        reservation_rows = await (
            StockReservation.filter(
                product_variant__in=ids, state__in=["Reserved", "Partially Consumed"]
            )
            .order_by()
            .annotate(reserved=Sum("quantity"), consumed=Sum("quantity_consumed"))
            .group_by("product_variant__id")
            .all()
        )
        # Pending incoming/outgoing, mirroring the product-level aggregation. Demand
        # lives on the TransferPlan: an outbound plan that can't reserve stock stays
        # pending with no TransferLine yet (see TransferPlan.explode), so counting lines
        # would silently drop it. Aggregate plan demand and net out what lines have
        # already completed (done_qty).
        async def _by_variant(model, column, alias, move_types):
            rows = await (
                model.filter(
                    product_variant__in=ids,
                    transfer__state__nin=finished_states,
                    transfer__transfer_type__move_type__in=move_types,
                )
                .order_by()
                .annotate(**{alias: Sum(column)})
                .group_by("product_variant__id")
                .all()
            )
            return {row["product_variant__id"]: (row.get(alias) or 0) for row in rows}

        incoming_types = ["Receipt", "Internal"]
        outgoing_types = ["Delivery", "Internal"]
        incoming_demand = await _by_variant(TransferPlan, "quantity", "demand", incoming_types)
        incoming_done = await _by_variant(TransferLine, "done_qty", "done", incoming_types)
        outgoing_demand = await _by_variant(TransferPlan, "quantity", "demand", outgoing_types)
        outgoing_done = await _by_variant(TransferLine, "done_qty", "done", outgoing_types)

        on_hand_by_variant = {r["product_variant__id"]: (r.get("on_hand") or 0) for r in on_hand_rows}
        reserved_by_variant = {
            r["product_variant__id"]: (r.get("reserved") or 0) - (r.get("consumed") or 0)
            for r in reservation_rows
        }

        for record in plain:
            total_on_hand = on_hand_by_variant.get(record.id, 0)
            record.qty_on_hand = total_on_hand
            record.qty_available = total_on_hand - reserved_by_variant.get(record.id, 0)
            record.qty_incoming = incoming_demand.get(record.id, 0) - incoming_done.get(record.id, 0)
            record.qty_outgoing = outgoing_demand.get(record.id, 0) - outgoing_done.get(record.id, 0)

    async def _compute_kit_variant_stock(self):
        """Virtual stock for a kit variant: how many could be put together now."""
        self.qty_on_hand, self.qty_available = await self.kit_quantities()
        self.qty_incoming = 0
        self.qty_outgoing = 0

    async def kit_quantities(self):
        """``(on_hand, available)`` — how many of this kit variant its components make up.

        Read from the bill as it applies to THIS variant (nested kits flattened), so a line
        for another variant does not hold it back. The one answer: a kit product's own
        figure is the sum of its variants' (`Product._compute_kit_stock_quantities`).
        """
        Bom = get_model("Bom")
        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")

        bom = await Bom.find_bom(product=self.product_id, product_variant=self)
        components = await bom.get_flattened_components(self) if bom else None
        if not components:
            return 0, 0

        min_on_hand = float("inf")
        min_available = float("inf")

        for variant_id, qty_per_unit in components.items():
            if qty_per_unit <= 0:
                continue

            on_hand = await StockLevel.physical(product_variant=variant_id).sum("quantity") or 0

            reserved = (
                await StockReservation.filter(
                    product_variant=variant_id,
                    state__in=["Reserved", "Partially Consumed"],
                ).sum("quantity")
                or 0
            )

            consumed = (
                await StockReservation.filter(
                    product_variant=variant_id,
                    state__in=["Reserved", "Partially Consumed"],
                ).sum("quantity_consumed")
                or 0
            )

            available = on_hand - (reserved - consumed)

            min_on_hand = min(min_on_hand, on_hand / qty_per_unit)
            min_available = min(min_available, available / qty_per_unit)

        on_hand = max(0, math.floor(min_on_hand)) if min_on_hand != float("inf") else 0
        available = max(0, math.floor(min_available)) if min_available != float("inf") else 0
        return on_hand, available

    async def effective_shipping_weight(self):
        """The weight to rate this variant's shipping by, in the product's weight UoM.

        A kit is never weighed as itself. It explodes into components at delivery, so the
        components are the goods that physically ship — which is why its weight is ROLLED UP
        from its bill here rather than typed onto the bundle. A stored kit weight is a
        duplicated fact: nothing keeps it in step with the components, and the two shipping
        paths then disagree about the same order. The carrier's own parcel builder already
        weighs `transfer.plans` (component rows), so rolling the line-level estimate up from
        the same bill makes the estimate and the actual agree by construction instead of by
        someone remembering to retype a number after editing the bill.

        Weighed as itself, a kit rated at whatever was typed — or, blank, at the
        `_estimated_parcels` floor of one unit, which is a plausible wrong number rather than
        an obviously broken one.

        Nested kits need no special case: `get_flattened_components` recurses to leaf non-kit
        variants, so a kit of kits totals its real contents.
        """
        await self.fetch_related("product")
        product = self.product

        if not product or not product.is_kit:
            # Variant override wins; the template's weight is the fallback.
            return (self.weight) or (product.weight if product else 0.0)

        Bom = get_model("Bom")
        bom = await Bom.find_bom(product=product, product_variant=self)
        if not bom:
            return 0.0

        components = await bom.get_flattened_components(self)
        if not components:
            return 0.0

        ProductVariant = get_model("ProductVariant")
        leaves = await (
            ProductVariant.filter(id__in=list(components.keys()))
            .prefetch_related("product")
            .all()
        )

        total = 0.0
        for leaf in leaves:
            unit = leaf.weight or (leaf.product.weight if leaf.product else 0.0)
            total += unit * (components.get(leaf.id) or 0.0)
        return total

    @Model.calculate()
    async def compute_bom_count(self):
        """BoMs that apply to THIS variant — not the template's total.

        A BoM either names a variant or leaves `product_variant` empty, which means it applies
        to every variant of the product. So a variant's BoMs are its own plus the product-wide
        ones; counting the template's rows would promise BoMs that don't build this variant.
        """
        Bom = get_model("Bom")
        records = [record for record in self if record.id]
        for record in self:
            record.bom_count = 0
        if not records:
            return

        # One query for the page. A variant's BoMs are the ones naming it plus the
        # product-wide ones, so both are counted here and distributed below — asking per
        # variant was a round trip per row of any variant list.
        variant_ids = [record.id for record in records]
        product_ids = {record.product_id for record in records if record.product_id}
        rows = await (
            Bom.filter(
                Q(product_variant__in=variant_ids) | Q(product_variant=None),
                product__in=list(product_ids),
                active=True,
            )
            .with_fields("id", "product", "product_variant")
            .all()
        )
        for record in records:
            record.bom_count = sum(
                1
                for row in rows
                if row.product_id == record.product_id
                and row.product_variant_id in (None, record.id)
            )

    async def action_view_boms(self):
        """Open the BoMs that build this variant (its own + the product-wide ones)."""
        return await get_action(
            identifier="bom_action",
            global_filter=(
                f"Q(product__id__eq={self.product_id}) & "
                f"(Q(product_variant__id__eq={self.id}) | Q(product_variant=None))"
            ),
        )

    async def action_view_stock(self):
        """View stock levels for this product variant."""
        return await get_action(
            identifier="stock_level_action",
            global_filter=f"Q(product_variant__id={self.id})",
        )

    async def action_adjust_quantity(self):
        """Open the quick single-variant stock adjustment wizard."""
        return {
            "type": "wizard",
            "model": "AdjustQuantityWizard",
            "title": t("Adjust Quantity"),
            "ctx": {
                "active_id": self.id,
                "default_product_variant": self.id,
            },
        }

    async def action_view_incoming(self):
        """View pending incoming transfers for this product variant."""
        return await self._action_view_pending_transfers(["Receipt", "Internal"])

    async def action_view_outgoing(self):
        """View pending outgoing transfers for this product variant."""
        return await self._action_view_pending_transfers(["Delivery", "Internal"])

    async def _action_view_pending_transfers(self, move_types):
        """Open the transfers behind the Incoming / Outgoing counts on the form.

        Resolved by the same `Transfer.pending_for_variants` the counts are derived
        from, so the number on the button and the rows behind it can't disagree.
        """
        Transfer = get_model("Transfer")
        transfer_ids = await Transfer.pending_for_variants([self.id], move_types)

        if not transfer_ids:
            return await get_action(identifier="transfer_action", global_filter="Q(id__eq=-1)")

        return await get_action(
            identifier="transfer_action",
            global_filter=f"Q(id__in={list(transfer_ids)})",
        )
