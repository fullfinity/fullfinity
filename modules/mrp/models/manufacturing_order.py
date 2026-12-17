# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from fullfinity.engine.context import env_ctx
from fullfinity.engine.utils import rounding_to_digits
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.utils import is_zero
from datetime import datetime, timedelta


# Operations a planning pass may place. Anything further along records what actually
# happened (or is happening) and is a fixed obstacle the planner works around, never
# something it moves.
_SCHEDULABLE_WO_STATES = ["Pending", "Ready"]


class ManufacturingOrder(Model):
    """
    Manufacturing Order - the core production document.

    Lifecycle: Draft -> Confirmed -> In Progress -> Done / Cancelled

    On Confirm:
    1. Creates component picking transfer with plans from BOM
    2. Creates WorkOrders from BOM operations
    3. Creates a Transfer (component picking) from Stock -> Production location
    4. Confirms the Transfer (reserves stock via existing reservation system)

    On Produce:
    1. Consumes components (validates the picking Transfer)
    2. Produces finished goods (TransferMove: Production -> Stock)
    3. Creates backorder if partial production
    """

    _verbose_name = "Manufacturing Order"
    _collaborate = True
    _track = True
    _order_by = ["scheduled_start DESC", "name DESC"]
    _controlled_edits = [{
        "rows": True,
        "exclusions": ["state"],
        "condition": "Q(state__in=['Done', 'Cancelled'])",
    }]

    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        calculate="compute_name",
        store=True,
    )
    state = Selection(
        choices=["Draft", "Confirmed", "In Progress", "Done", "Cancelled"],
        default="Draft",
        description="Status",
        clone=False,  # a cloned MO starts fresh as a Draft
    )
    priority = Integer(
        default=0,
        description="Priority",
        hint="Higher numbers indicate higher priority for scheduling.",
    )

    # Product to manufacture
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="manufacturing_orders",
        required=True,
        description="Product",
        on_delete="RESTRICT",
    )
    # Product template behind the variant (used by the form for the lot filter
    # / default_product and for grouping/reporting).
    product = ManyToOne(
        "Product",
        related_name="manufacturing_orders_product",
        related_field="product_variant__product",
        store=False,
        description="Product",
        on_delete="SET NULL",
    )
    # The product's production bill and its own unit, on every path — the form, the API,
    # an import (`compute_from_product`). An order raised with nothing but the product and
    # a quantity was refused for want of a bill the form would have picked. Both stay
    # editable: a bill or unit somebody chooses stands until the product changes.
    bom = ManyToOne(
        "Bom",
        related_name="manufacturing_orders",
        required=True,
        description="Bill of Materials",
        on_delete="RESTRICT",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    subcontractor = ManyToOne(
        "Contact",
        related_name="subcontract_manufacturing_orders",
        on_delete="SET NULL",
        description="Subcontractor",
        hint="Set for subcontracted production — the vendor manufactures the product. "
        "Defaults from the BoM's subcontractor when the BoM is a Subcontract BoM.",
    )
    quantity = Float(
        default=1.0,
        required=True,
        description="Quantity to Produce",
        precision="uom__rounding",
        suffix_field="uom",
    )
    qty_produced = Float(
        default=0.0,
        description="Quantity Produced",
        precision="uom__rounding",
        suffix_field="uom",
        clone=False,  # runtime output, not part of a fresh draft
    )
    uom = ManyToOne(
        "UoM",
        related_name="manufacturing_orders",
        description="Unit of Measure",
        on_delete="RESTRICT",
        filter="Q(category=product_uom_category)",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    # The product's own UoM category — scopes the UoM picker to interchangeable units.
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="manufacturing_orders_product_uom_cat",
        description="Product UoM Category",
        related_field="product_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )

    # Lot for finished product
    lot = ManyToOne(
        "Lot",
        related_name="manufacturing_orders",
        description="Lot/Serial Number",
        on_delete="SET NULL",
        hint="Lot or serial number for the produced product.",
        clone=False,  # the finished-goods lot is assigned at production time
    )

    # Dates
    scheduled_start = Datetime(
        description="Scheduled Start",
        default=lambda self: utc_now(),
    )
    scheduled_end = Datetime(
        description="Scheduled End",
        calculate="compute_scheduled_end",
        store=True,
    )
    actual_start = Datetime(description="Actual Start", clone=False)
    actual_end = Datetime(description="Actual End", clone=False)

    # When the goods are OWED — the date of the demand that raised this order, kept
    # rather than consumed.
    #
    # `scheduled_start` is derived FROM this (deadline less the lead time and buffer) and
    # `scheduled_end` is derived from that in turn, so both move with the plan. Neither is
    # a commitment, and until this field existed nothing on the order was: procurement
    # computed a start date from the demand date and then discarded the demand date. That
    # left two things measuring against a target that moves whenever the schedule does —
    # "is this order late" and, in the planning add-on, the lateness the solver minimises.
    #
    # Empty on an order somebody raised by hand: it is owed to nobody in particular, and
    # inventing a date would be inventing a commitment.
    date_deadline = Datetime(
        description="Deadline",
        hint="When these goods are needed. Set from the demand that raised the order — "
             "a delivery, a parent order's components, or a replenishment.",
        # A duplicate is a new run, not another claim on the original's date.
        clone=False,
    )

    # Location fields
    warehouse = ManyToOne(
        "Warehouse",
        related_name="manufacturing_orders",
        required=True,
        description="Warehouse",
        on_delete="RESTRICT",
        default=lambda self: self.get_default_warehouse(),
    )

    async def get_default_warehouse(self):
        # The order's OWN company wins when known (provided in create vals — create()
        # applies vals before defaults run — or set on an existing record), so an MO
        # raised for another company defaults to THAT company's warehouse, not the
        # creating user's (which would cross companies and be refused by the same-company
        # reference check). Only a truly company-less new MO falls back to the user.
        company = None
        if self.company_id:
            await self.fetch_related("company")
            company = self.company
        if not company:
            company = await get_user_company(self)
        if company:
            return await get_model("Warehouse").main_for_company(company.id)
        return None

    production_location = ManyToOne(
        "Location",
        related_name="manufacturing_orders_production",
        description="Production Location",
        on_delete="RESTRICT",
        hint="Location where production happens (virtual Production location).",
        # A storage or customer location here would book production into real stock.
        filter="Q(location_type='Production')",
        # Where the warehouse says, on every path (`compute_locations`); editable.
        calculate="compute_locations",
        store=True,
        readonly=False,
    )
    source_location = ManyToOne(
        "Location",
        related_name="manufacturing_orders_source",
        description="Components Location",
        on_delete="RESTRICT",
        hint="Location where components are picked from (usually Stock).",
        filter="Q(location_type='Storage')",
        calculate="compute_locations",
        store=True,
        readonly=False,
    )
    dest_location = ManyToOne(
        "Location",
        related_name="manufacturing_orders_dest",
        description="Finished Goods Location",
        on_delete="RESTRICT",
        hint="Location where finished goods are stored (usually Stock).",
        filter="Q(location_type='Storage')",
        calculate="compute_locations",
        store=True,
        readonly=False,
    )

    # Company
    company = ManyToOne(
        "Company",
        related_name="manufacturing_orders",
        description="Company",
        on_delete="CASCADE",
        related_field="warehouse__company",
        store=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="manufacturing_orders",
        description="Currency",
        on_delete="RESTRICT",
        default=lambda self: self.get_default_currency(),
    )

    # Linked transfers for component picking. On a multi-step warehouse the components
    # travel through a chain of transfers: `picking_transfer` is its head (the pick out
    # of stock, what a user clicks to see the pick list) and `component_transfer` is its
    # tail — the leg that lands in Production and therefore records consumption. On a
    # Direct warehouse the chain is one transfer and both point at it.
    picking_transfer = ManyToOne(
        "Transfer",
        related_name="manufacturing_orders_picking",
        description="Component Picking",
        on_delete="SET NULL",
        clone=False,  # the picking transfer is created on confirm
    )
    component_transfer = ManyToOne(
        "Transfer",
        related_name="manufacturing_orders_consuming",
        description="Component Consumption",
        on_delete="SET NULL",
        clone=False,
        hint="The final leg of the component chain — the transfer that moves components into "
        "Production and records what was actually consumed.",
    )
    finished_transfer = ManyToOne(
        "Transfer",
        related_name="manufacturing_orders_finished",
        description="Finished Goods Storage",
        on_delete="SET NULL",
        clone=False,
        hint="First leg of the finished-goods chain, when the warehouse stores finished goods "
        "in two steps. Empty on a Direct warehouse, where production lands straight in stock.",
    )

    # Backorder fields
    backorder_of = ManyToOne(
        "ManufacturingOrder",
        related_name="backorders",
        description="Back Order Of",
        on_delete="SET NULL",
        clone=False,  # a clone isn't a backorder of the original's source
    )

    # Multi-level MRP: parent/child MO hierarchy
    parent_manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="child_manufacturing_orders",
        description="Parent Manufacturing Order",
        on_delete="SET NULL",
        hint="The parent MO that triggered creation of this child MO.",
        clone=False,  # a clone is a standalone MO, not a child of the same parent
    )

    # Origin document reference
    # Indexed because it is looked up, not just displayed: a sale order's "Manufacturing"
    # smart button counts the MOs it raised by matching this against the order name
    # (see sale_mrp.compute_mo_count — the On-Demand route copies the order name in
    # here, and an order name never changes once assigned). Unindexed that is a scan of
    # every manufacturing order ever created, on every sale-order form open.
    origin = Char(max_length=255, description="Source", clone=False, index=True)

    # How the goods were described on the demand that raised this order. `origin` names
    # WHICH document; this is what that document's line actually said — the engraving, the
    # customer's finish, the spec the operator has to build to. Nothing else on the MO can
    # express it: the product is the catalogue entry and the components come from the BoM.
    # Blank for demand nobody wrote a description for (a reorder rule, a manual MO).
    description = Text(
        description="Description",
        hint="How the goods were described on the order this was raised for.",
        clone=False,  # a clone is a fresh order, not a second build of that same request
    )

    # Post-confirmation / runtime children are NOT copied when the MO is cloned —
    # they belong to the original's transfers/work-order run. Declared explicitly
    # (instead of relying on the auto-generated reverse relation) so `clone=False`
    # can be set. A duplicate is instead PLANNED from its bill, components and work
    # orders both, exactly as choosing the bill on a new order plans it (see `create`).
    component_lines = OneToMany(
        "TransferLine",
        related_name="manufacturing_order",
        description="Component Lines",
        clone=False,
    )
    # Per-component demand from the picking transfer — the stable list shown on the
    # MO after confirm (every component, reserved or not). See TransferPlanMrp.
    component_plans = OneToMany(
        "TransferPlan",
        related_name="manufacturing_order",
        description="Components",
        clone=False,
    )
    work_orders = OneToMany(
        "WorkOrder",
        related_name="manufacturing_order",
        description="Work Orders",
        clone=False,
    )
    backorders = OneToMany(
        "ManufacturingOrder",
        related_name="backorder_of",
        description="Backorders",
        clone=False,
    )
    child_manufacturing_orders = OneToMany(
        "ManufacturingOrder",
        related_name="parent_manufacturing_order",
        description="Child Manufacturing Orders",
        clone=False,
    )

    # Computed fields
    progress = Float(
        default=0.0,
        description="Progress (%)",
        calculate="compute_progress",
        store=False,
    )
    # Production cost is manager-only, and the gate is declared HERE rather than only on
    # the views: a `groups:` in view YAML is evaluated by the client, so it hides a widget
    # while the number still ships in the payload and can be summed by a chart or pivot.
    # `groups=` on the field is the data-level gate — serialize() omits the value and the
    # aggregate paths refuse it. Work-order cost and the work centre's rate carry the same
    # gate; the three add up to the same figure, so restricting one alone is cosmetic.
    total_cost = Monetary(
        default=0.0,
        description="Total Cost",
        currency_field="currency",
        calculate="compute_total_cost",
        store=True,
        groups=["mrp_manager_group"],
    )
    is_late = Boolean(
        default=False,
        description="Is Late",
        calculate="compute_is_late",
        track=True,
        store=True,
    )
    is_on_time = Boolean(
        default=False,
        description="On Time",
        calculate="compute_is_on_time",
        store=True,
    )
    cycle_days = Float(
        default=0.0,
        description="Cycle Time (Days)",
        calculate="compute_cycle_days",
        store=True,
    )
    lead_time_days = Float(
        default=0.0,
        description="Lead Time (Days)",
        calculate="compute_lead_time_days",
        store=True,
    )
    components_ready = Boolean(
        default=False,
        description="Components Ready",
        calculate="compute_components_ready",
        store=False,
    )
    availability = Selection(
        choices=["Available", "Partially Available", "Awaiting Stock"],
        description="Availability",
        calculate="compute_availability",
        track=True,
        store=True,
    )
    component_notice = Text(
        description="Component Notice",
        calculate="compute_component_notice",
        store=False,
        hint="Warning shown as an Alert on the Components tab when components are short and "
        "the user must act — nothing reserved vs. partly reserved. Empty otherwise; a "
        "shortfall that resolves on its own goes to incoming_component_notice instead.",
    )
    incoming_component_notice = Text(
        description="Incoming Component Notice",
        calculate="compute_incoming_component_notice",
        store=False,
        hint="Informational Alert on the Components tab for components that need no action "
        "because supply is already on its way. Empty otherwise.",
    )
    picking_count = Integer(
        default=0,
        description="Pickings",
        calculate="compute_picking_count",
        store=False,
    )
    child_mo_count = Integer(
        default=0,
        description="Child MOs",
        calculate="compute_child_mo_count",
        store=False,
    )
    scrap_count = Integer(
        default=0,
        description="Scraps",
        calculate="compute_scrap_count",
        store=True,
    )
    unbuild_count = Integer(
        default=0,
        description="Unbuilds",
        aggregate=Count("unbuild_orders"),
        store=False,
    )

    async def get_default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("id")
    async def compute_name(self):
        for record in self:
            if not record.id:
                record.name = "New"
                continue
            record.name = f"MO-{str(record.id).zfill(5)}"

    @Model.calculate("quantity", "bom", "scheduled_start", "product_variant")
    async def compute_scheduled_end(self):
        """Estimate the finish date: BOM operations if routed, else the product's lead time.

        Operations are the precise answer and win whenever the BOM has them. Most
        manufacturers never define work centers, though, and for them the product's
        Manufacturing Lead Time is the whole statement of how long a build takes —
        without it every unrouted order would plan to start and finish in the same
        instant, which is what made the field meaningless before.
        """
        for record in self:
            if not record.scheduled_start:
                record.scheduled_end = record.scheduled_start
                continue

            # Ensure scheduled_start is a datetime (may be string from UI effect)
            start = record.scheduled_start
            if isinstance(start, str):
                try:
                    start = datetime.fromisoformat(start)
                except (ValueError, TypeError):
                    record.scheduled_end = record.scheduled_start
                    continue

            total_minutes = 0
            if record.bom_id:
                # The longest path through the routing, not the sum of it: operations
                # a bill says may run at once do.
                total_minutes = await record.bom.routing_duration(record.quantity or 1)

            if total_minutes > 0:
                record.scheduled_end = start + timedelta(minutes=total_minutes)
                continue

            lead_days = 0
            if record.product_variant_id:
                await record.fetch_related("product_variant__product")
                product = record.product_variant.product
                if product:
                    lead_days = product.manufacturing_lead_time or 0
            record.scheduled_end = start + timedelta(days=lead_days) if lead_days else start

    # What was made against what was asked for, as one line — "1/1 Unit".
    #
    # A finished order has nothing left to decide: To Produce cannot change, Produced will
    # not move again, and the unit is the same one in both. Three captions for one settled
    # fact is three things to read where there is one thing to know, so the rail collapses
    # them once the order is Done and keeps the separate, editable fields while it is not.
    production_summary = Char(
        max_length=64,
        description="Produced",
        calculate="compute_production_summary",
        store=False,
    )

    @Model.calculate("qty_produced", "quantity", "uom")
    async def compute_production_summary(self):
        # One fetch per LEVEL for the whole page, not one per row — this sits on the order
        # list's detail rail as readily as on the form.
        await self.fetch_related("product_variant__product__uom")
        for record in self:
            # The order's own unit, falling back to the product's. `uom` is filled by the
            # form's product effect, so an order raised anywhere else — procurement, the
            # API, a child order off a bill — carries none, and its quantity still means
            # the product's own unit (which is what `action_produce` converts against).
            # Without the fallback a perfectly ordinary order read "1/1" with no unit.
            unit = record.uom
            if not unit and record.product_variant and record.product_variant.product:
                unit = record.product_variant.product.uom
            # At the UNIT's own precision, like every other quantity in the product
            # (`precision="uom__rounding"` does this for the fields beside it). `:g` was
            # wrong in both directions: it printed 2.5 for a unit that measures to 2.500,
            # and it would print a float's tail for one that does not measure fractions
            # at all. `default=0` is the quantity convention — see rounding_to_digits.
            digits = rounding_to_digits(unit.rounding if unit else None, default=0)
            produced = f"{record.qty_produced:.{digits}f}"
            ordered = f"{record.quantity:.{digits}f}"
            record.production_summary = f"{produced}/{ordered} {unit.name if unit else ''}".strip()

    @Model.calculate("qty_produced", "quantity")
    async def compute_progress(self):
        for record in self:
            if not record.quantity or record.quantity <= 0:
                record.progress = 0
                continue
            record.progress = min(100.0, (record.qty_produced / record.quantity) * 100)

    @Model.calculate(
        "component_lines",
        "component_lines__done_qty",
        "lines",
        "lines__consumed_qty",
        "lines__quantity",
        "work_orders",
        "work_orders__cost",
        "product",
        "product_variant",
    )
    async def compute_total_cost(self):
        """Sum of component costs + work order costs.

        Recomputes when the MO's own component/MO lines or work orders change. Note: the
        per-unit product cost read via product.get_cost() is deliberately NOT a dependency —
        the total is an as-consumed snapshot of this MO's lines, not a live mirror of the
        product master cost."""
        for record in self:
            component_cost = 0
            work_cost = 0

            # Prefer TransferLines (carry actual `done_qty`); fall back to
            # MO lines (carry `consumed_qty`, or the planned `quantity` as
            # an estimate when nothing has been consumed yet).

            if record.component_lines:
                for line in record.component_lines:
                    consumed = line.done_qty
                    await line.fetch_related("product_variant")
                    await line.product_variant.fetch_related("product")
                    product = line.product_variant.product
                    unit_cost = await product.get_cost() if product else 0
                    component_cost += consumed * unit_cost
            else:
                for line in record.lines or []:
                    consumed = line.consumed_qty or line.quantity or 0
                    await line.fetch_related("product_variant")
                    await line.product_variant.fetch_related("product")
                    product = line.product_variant.product
                    unit_cost = await product.get_cost() if product else 0
                    component_cost += consumed * unit_cost

            for wo in record.work_orders or []:
                work_cost += wo.cost

            record.total_cost = component_cost + work_cost

    @Model.calculate("scheduled_start", "state", "date_deadline")
    async def compute_is_late(self):
        """Past what this order owes.

        Against the DEADLINE when there is one — the date the goods are needed, which is
        the only date here that does not move when the plan does. An order still running
        after it is late whatever state it is in; that is the whole point of a commitment.

        With no deadline (an order raised by hand, owed to nobody), the best available
        proxy is the one this used to be: a planned start that has passed on an order
        nobody has begun.
        """
        now = utc_now()
        for record in self:
            if record.state in ["Done", "Cancelled"]:
                record.is_late = False
                continue
            if record.date_deadline:
                record.is_late = record.date_deadline < now
                continue
            if record.scheduled_start and record.scheduled_start < now:
                record.is_late = record.state in ["Draft", "Confirmed"]
            else:
                record.is_late = False

    @Model.calculate("actual_end", "scheduled_end", "state")
    async def compute_is_on_time(self):
        for record in self:
            if record.state != "Done":
                record.is_on_time = False
                continue
            if record.actual_end and record.scheduled_end:
                record.is_on_time = record.actual_end <= record.scheduled_end
            else:
                record.is_on_time = False

    @Model.calculate("actual_start", "actual_end", "state")
    async def compute_cycle_days(self):
        for record in self:
            if record.state == "Done" and record.actual_start and record.actual_end:
                delta = record.actual_end - record.actual_start
                record.cycle_days = round(delta.total_seconds() / 86400, 1)
            else:
                record.cycle_days = 0.0

    @Model.calculate("actual_end", "scheduled_start", "state")
    async def compute_lead_time_days(self):
        for record in self:
            if record.state == "Done" and record.actual_end and record.scheduled_start:
                delta = record.actual_end - record.scheduled_start
                record.lead_time_days = round(delta.total_seconds() / 86400, 1)
            else:
                record.lead_time_days = 0.0

    @Model.calculate("picking_transfer", "component_transfer")
    async def compute_components_ready(self):
        """Whether components have reached the production floor and can be consumed.

        The chain's FINAL leg is the one that moves components into Production, and it
        is validated by the Produce wizard with the operator's actual consumed
        quantities — exactly as the single transfer is on a Direct warehouse. So the
        earlier legs (staging into Pre-Production, Pick QC) must be Done, but the final
        leg must still be OPEN. Requiring the whole chain to be Done, as this once did,
        left nothing for the wizard to write consumption onto: it skipped the already-
        validated transfer and the operator's component grid was silently discarded.
        """
        for record in self:
            if not record.picking_transfer:
                record.components_ready = False
                continue

            chain = await record.chain_transfers(record.picking_transfer)
            staged, final = chain[:-1], chain[-1]

            # Every staging leg must have physically happened...
            if not all(leg.state in ["Done", "Cancelled"] for leg in staged):
                record.components_ready = False
                continue

            # ...and the consuming leg must still be open for the wizard to write onto.
            # Waiting (nothing reserved) counts: whether production may go ahead short is
            # the Produce panel's call — it tops up the reservation, and under Block
            # Production When Short it refuses NAMING the short components. Hiding the
            # button instead explained nothing, and with the setting off it made the
            # promised "production proceeds" impossible for a component with nothing
            # reserved.
            record.components_ready = final.state in ["Waiting", "Ready", "In Progress", "Done"]

    @Model.calculate(
        "state",
        "picking_transfer",
        "component_transfer",
        "uom",
        # What the value is actually MADE of. A reservation is a write to a transfer LINE,
        # and a line carries `manufacturing_order` — so naming the collection lets the
        # engine's parent recompute reach this field when one is reserved or released.
        # Without it the only declared triggers were the transfer LINK and the state,
        # neither of which a reservation touches: the badge kept whatever was true at
        # confirm, and every path that reserved had to remember to refresh it by hand.
        "component_lines",
        "component_lines__reservation",
    )
    async def compute_availability(self):
        """How much of this order's component demand is actually held for it.

        Measured against the live leg's demand PLANS, not its transfer lines. Lines are
        the *result* of reserving, so unreserving deletes them — reading line counts
        reported "Available" precisely when nothing was reserved. A plan carries the
        demand and its exploded (reserved) quantity, so the two stay distinguishable.

        EMPTY unless the order is live. A draft has raised no demand yet — components are
        only reserved from confirm onwards — so reporting it "Awaiting Stock" invented a
        shortage that nothing is waiting on, and every draft row in the list wore a red
        badge. Depends on `state` so the value actually clears as the order leaves Draft
        and again when it closes.
        """
        TransferPlan = get_model("TransferPlan")
        for record in self:
            if record.state not in ["Confirmed", "In Progress"]:
                record.availability = None
                continue

            leg = await record._active_component_leg()
            if not leg:
                # Every leg has run: the components have physically reached the floor.
                record.availability = "Available"
                continue

            total_demand = 0.0
            reserved_total = 0.0
            fully_reserved = True
            # Derive the leg's plans as ONE set, not one at a time. `shortfall` is summed
            # over the plans' transfer lines, so hydrating it per plan costs a query each —
            # and this runs behind a sale line's stock indicator, where it turned reading one
            # order into dozens of round-trips. Fetched without the plans' other computed
            # fields for the same reason, then hydrated for exactly the one field read below.
            plans = await TransferPlan.filter(transfer=leg).skip_calculated_fields().all()
            if plans:
                await RecordList(plans).hydrate_calculated_fields(only_fields={"shortfall"})
                await RecordList(plans).fetch_related("uom")
            for plan in plans:
                demand = plan.quantity
                if demand <= 0:
                    continue
                total_demand += demand

                rounding = plan.uom.rounding if plan.uom else None
                # What is HELD, not what has a row. Every unit has an operation line now,
                # held or not, so the row count says nothing about component availability.
                unheld = plan.unreserved_quantity
                if not is_zero(unheld, rounding=rounding):
                    fully_reserved = False
                reserved_total += max(demand - unheld, 0)

            if total_demand <= 0 or fully_reserved:
                record.availability = "Available"
            elif reserved_total > 0:
                record.availability = "Partially Available"
            else:
                record.availability = "Awaiting Stock"

    async def _component_message(self):
        """This order's component-shortfall banner, as ``(kind, message)``.

        Delegates to the component leg, which already works out whether a shortfall is
        something to act on ("warning") or resolves on its own because supply is already
        coming ("info"). Reusing it keeps ONE wording for the situation: the order and its
        picking cannot describe the same shortfall two different ways.

        The order screen never had this banner, which is why a partly-reserved order could
        only show a two-word availability badge — the badge says *what*, this says *why*
        and *what to do*, and unlike a toast it is still there after a refresh.
        """
        if self.state not in ["Confirmed", "In Progress"]:
            return None, ""
        leg = await self._active_component_leg()
        if not leg:
            return None, ""
        return await leg._reservation_message()

    @Model.calculate("state", "picking_transfer", "component_transfer")
    async def compute_component_notice(self):
        """Shortfall warning for the Components tab — see `_component_message`."""
        for record in self:
            kind, message = await record._component_message()
            record.component_notice = message if kind == "warning" else ""

    @Model.calculate("state", "picking_transfer", "component_transfer")
    async def compute_incoming_component_notice(self):
        """"Supply is on its way" reassurance for the Components tab — see `_component_message`."""
        for record in self:
            kind, message = await record._component_message()
            record.incoming_component_notice = message if kind == "info" else ""

    # Material-availability policy enforcement lives on the Produce wizard
    # (`ProduceWizard._enforce_material_policy`) so it can measure against the
    # operator's actual per-component consumed quantities, not just the planned lines.

    @Model.calculate("picking_transfer", "finished_transfer")
    async def compute_picking_count(self):
        """Count every transfer this MO owns — both the component chain and the
        finished-goods chain. Counting only the head hid the downstream legs of a
        multi-step warehouse behind a smart button that read "1"."""
        for record in self:
            count = 0
            if record.picking_transfer:
                count += len(await record.chain_transfers(record.picking_transfer))
            if record.finished_transfer:
                count += len(await record.chain_transfers(record.finished_transfer))
            record.picking_count = count

    @Model.calculate()
    async def compute_child_mo_count(self):
        ids = [r.id for r in self if r.id]
        if not ids:
            for record in self:
                record.child_mo_count = 0
            return
        MO = get_model("ManufacturingOrder")
        rows = await MO.filter(parent_manufacturing_order__in=ids).values("parent_manufacturing_order").all()
        count_map = {}
        for row in rows:
            pid = row["parent_manufacturing_order"]
            count_map[pid] = count_map.get(pid, 0) + 1
        for record in self:
            record.child_mo_count = count_map.get(record.id, 0)

    @Model.calculate("scrap_orders")
    async def compute_scrap_count(self):
        ids = [r.id for r in self if r.id]
        if not ids:
            for record in self:
                record.scrap_count = 0
            return
        ScrapOrder = get_model("ScrapOrder")
        rows = await ScrapOrder.filter(manufacturing_order__in=ids).values("manufacturing_order").all()
        count_map = {}
        for row in rows:
            mid = row["manufacturing_order"]
            count_map[mid] = count_map.get(mid, 0) + 1
        for record in self:
            record.scrap_count = count_map.get(record.id, 0)

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.calculate("product_variant")
    async def compute_from_product(self):
        """The bill the product is made from, and the product's own unit.

        Cleared with the product (the `bom` effect then empties the component lines), and
        re-resolved on every product change — when the new product has no producible bill
        the previous product's must not survive it. The bill is asked of
        `Bom.find_production_bom`, the one resolver (a PLM install picks the effective
        revision there), once per distinct product on the page.
        """
        await self.fetch_related(
            "product_variant", "product_variant__product", "product_variant__product__uom"
        )
        Bom = get_model("Bom")
        boms = {}
        for order in self:
            variant = order.product_variant
            if not variant or not variant.product:
                order.bom = None
                order.uom = None
                continue
            key = (variant.product_id, variant.id)
            if key not in boms:
                boms[key] = await Bom.find_production_bom(
                    product=variant.product, product_variant=variant
                )
            order.bom = boms[key]
            order.uom = variant.product.uom if variant.product.uom else order.uom

    @Model.calculate("warehouse")
    async def compute_locations(self):
        """Components picked from, and finished goods put back into, the warehouse's stock;
        production booked to its production location — or, for a warehouse without one,
        the first production location there is. A location the warehouse does not name
        is left as it stands."""
        await self.fetch_related(
            "warehouse", "warehouse__location_stock", "warehouse__location_production"
        )
        orders = list(self)
        # The first production location there is, read once for the page and only when an
        # order's warehouse names none and the order holds none either.
        fallback = None
        if any(
            order.warehouse
            and not order.warehouse.location_production
            and not order.production_location
            for order in orders
        ):
            fallback = await get_model("Location").filter(location_type="Production").first()
        for order in orders:
            warehouse = order.warehouse
            stock = warehouse.location_stock if warehouse else None
            order.source_location = stock or order.source_location
            order.dest_location = stock or order.dest_location
            production = (warehouse.location_production if warehouse else None) or (
                order.production_location
            )
            if not production and warehouse:
                production = fallback
            order.production_location = production

    @Model.ui_effect("bom", "quantity", "uom", "product_variant")
    async def on_bom_change(self):
        """Plan the order from its BoM: what it consumes and what it runs. The variant
        being made is part of the question — a product-level bill may consume different
        components for each."""
        if not self.bom:
            self.lines = []
            self.work_orders = []
            return

        await self.fetch_related("bom", "product_variant")
        if not self.product_variant and await self.bom.varies_by_variant():
            # Nothing to plan until the variant is chosen; the components depend on it.
            self.lines = []
            self.work_orders = await self._plan_work_orders(await self._mo_qty_in_bom_uom())
            return

        bom_qty = self.bom.quantity or 1.0
        qty_in_bom_uom = await self._mo_qty_in_bom_uom()
        ratio = qty_in_bom_uom / bom_qty

        MOLine = get_model("ManufacturingOrderLine")
        new_lines = []
        for bom_line, component in await self.bom.lines_for(self.product_variant):
            if bom_line.is_byproduct:
                continue

            # Relations carry the RECORDS, not their ids: these lines are unsaved and
            # never re-queried, so an id would leave the grid's combos with an id-only
            # reference — no label to render, no columns for a compute to read.
            #
            # The order itself is one of those relations. A line's stock indicator is read
            # off the order (its warehouse), and a planned line that did not know its own
            # order answered "out of stock" for every component — the grid said nothing was
            # in stock for the whole bill until the first save, which is precisely when the
            # planner is deciding whether to raise the order at all.
            new_line = await MOLine.new(
                {
                    "manufacturing_order": self,
                    "product_variant": component,
                    "quantity": bom_line.required_qty(ratio),
                    "uom": bom_line.uom,
                }
            )
            new_lines.append(new_line)

        self.lines = new_lines
        self.work_orders = await self._plan_work_orders(qty_in_bom_uom)

    async def _plan_work_orders(self, qty_in_bom_uom):
        """The routing this order will run, as unsaved work orders in "Draft".

        The components of a draft order are visible before confirm; its operations
        were not — they only appeared once confirm had already created them, so
        there was no way to review the routing while the order could still be
        changed. They are planned here, beside the components and from the same
        BoM, and confirm promotes them rather than building a second set.

        Subcontracted production runs no internal operations — the vendor performs
        the labour — so it plans none. Read off the bill's subcontractor: naming a vendor
        is what makes a bill subcontracted, there is no type saying so.
        """
        if self.bom.subcontractor_id:
            return []

        WorkOrder = get_model("WorkOrder")
        return [await WorkOrder.new(vals) for vals in await self._planned_work_order_vals(qty_in_bom_uom)]

    async def _planned_work_order_vals(self, qty_in_bom_uom):
        """The draft work orders of this order's routing, as values — the one plan behind
        both the form (`_plan_work_orders`, unsaved) and a duplicate (saved by `create`)."""
        if self.bom.subcontractor_id:
            return []
        await self.bom.fetch_related("operations")
        planned = []
        for op in sorted(self.bom.operations or [], key=lambda o: o.sequence):
            await op.fetch_related("work_center")
            planned.append(
                {
                    "name": op.name,
                    "sequence": op.sequence,
                    "work_center": op.work_center,
                    "bom_operation": op,
                    "expected_duration": op.get_total_duration(qty_in_bom_uom),
                    "quantity": self.quantity,
                    "worksheet": op.worksheet or None,
                    "state": "Draft",
                }
            )
        return planned

    # =========================================================================
    # VALIDATIONS
    # =========================================================================

    @Model.validate("quantity")
    async def validate_quantity(self):
        if (self.quantity) <= 0:
            raise UserError("Quantity to produce must be greater than zero.")

    @Model.validate("bom", "product_variant")
    async def validate_bom_product_match(self):
        if self.bom and self.product_variant:
            await self.fetch_related("bom", "product_variant")
            await self.product_variant.fetch_related("product")
            await self.bom.fetch_related("product", "product_variant")
            if self.bom.product.id != self.product_variant.product.id:
                raise UserError("The selected BOM does not belong to this product.")
            if self.bom.product_variant and self.product_variant:
                if self.bom.product_variant.id != self.product_variant.id:
                    raise UserError("The selected BOM is for a different variant than the one selected.")

    @Model.validate("uom", "product_variant")
    async def validate_uom_category(self):
        """The production UoM must be interchangeable with the product's own UoM."""
        if not self.uom or not self.product_variant:
            return
        await self.fetch_related("uom", "product_variant")
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if not product:
            return
        await product.fetch_related("uom")
        product_uom = product.uom
        if not product_uom:
            return
        if not await self.uom.is_compatible(product_uom):
            await self.uom.fetch_related("category")
            await product_uom.fetch_related("category")
            uom_cat = self.uom.category.name if self.uom.category else "No Category"
            product_cat = product_uom.category.name if product_uom.category else "No Category"
            raise UserError(
                t(
                    "UoM '{uom_name}' ({uom_cat}) is not compatible with the product's "
                    "UoM '{product_uom_name}' ({product_cat}). "
                    "Please select a UoM from the same category.",
                    uom_name=self.uom.name,
                    uom_cat=uom_cat,
                    product_uom_name=product_uom.name,
                    product_cat=product_cat,
                )
            )

    @Model.validate("bom")
    async def validate_bom_is_producible(self):
        """A kit's bill lists what it explodes into, not what to build — so it can't drive an
        MO. Asked of the product's declaration, which is where kit-ness lives; the bill
        itself no longer carries a kind."""
        if not self.bom_id:
            return
        await self.fetch_related("bom", "bom__product")
        if self.bom.product and self.bom.product.is_kit:
            raise UserError(
                t(
                    "'{product}' is a kit, so it cannot be manufactured — untick 'Is a "
                    "Kit' on the product to produce it.",
                    product=self.bom.product.name,
                )
            )

    # =========================================================================
    # LIFECYCLE HOOKS
    # =========================================================================

    async def create(cls, records):
        result = await super().create(records)

        # Name depends on the auto-assigned id, so it can only be computed
        # after the insert. The `_from_calculate_cascade` flag tells the ORM
        # this is a derived-value write, not a user edit, so the collaboration
        # stays quiet (otherwise you'd see "Reference: None → MO-00069"
        # right after "Record Created").
        for mo in result:
            await mo.compute_name()
            await mo.with_ctx(_from_calculate_cascade=True).update(name=mo.name)

        # A duplicate is a new draft planned from its bill, as if the bill had just been
        # chosen on the form. Its component lines are a reverse relation and its work orders
        # are deliberately not copied (they belong to the original's run), and the form's
        # `on_bom_change` never fires for a bill that was copied rather than chosen — so
        # without this the copy opened with empty Components and Work Orders tabs.
        for mo in result:
            if mo.ctx.get("_from_clone") and mo.bom_id and mo.state == "Draft":
                await mo._plan_from_bom()

        # An order is supply on the Replenishment screen.
        await get_model("ReplenishmentNeed").queue_refresh({mo.product_variant_id for mo in result})
        return result

    async def _plan_from_bom(self):
        """Save this draft order's component lines and work orders, planned from its bill."""
        await self.fetch_related("bom")
        await self._expand_bom_lines()
        vals = await self._planned_work_order_vals(await self._mo_qty_in_bom_uom())
        if vals:
            await get_model("WorkOrder").create([{**v, "manufacturing_order": self} for v in vals])

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_confirm(self):
        """
        Confirm the manufacturing order.

        1. Create WorkOrders from BOM operations
        2. Create a Transfer for component picking (Stock -> Production)
        3. Confirm the picking transfer — which reserves whatever stock covers and
           raises supply orders (a child MO, a PO) for the shortfall of components
           set to "On Demand"

        Multi-level production is a CONSEQUENCE of step 3, not a separate step: a
        component that is made in-house and set to "On Demand" gets its child MO from
        the picking transfer's own procurement, netted against free stock and pegged
        back to this order. See `_create_picking_transfer`.
        """
        if self.state != "Draft":
            raise UserError("Only draft manufacturing orders can be confirmed.")

        await self.fetch_related(
            "bom",
            "product_variant",
            "warehouse",
            "production_location",
            "source_location",
            "dest_location",
        )
        await self.bom.fetch_related("lines", "operations", "subcontractor")

        # Expand BOM into component lines if they haven't been populated yet.
        # In the UI flow the `on_bom_change` effect builds these lines before
        # confirm; child/backorder/split MOs expand them explicitly via
        # `_expand_bom_lines()` before calling `action_confirm()`. Guard against
        # double-expansion so this stays a no-op when lines already exist.
        await self.fetch_related("lines")
        if not self.lines:
            await self._expand_bom_lines()

        # Subcontracted production is performed by an external vendor, so the BoM's
        # subcontractor carries onto the order and no internal work orders are made. The
        # bill naming a vendor is what marks it subcontracted; the order keeps its own copy
        # so a one-off change of who builds it never edits the recipe.
        subcontracted = bool(self.bom.subcontractor_id)
        if subcontracted and not self.subcontractor_id and self.bom.subcontractor:
            await self.update(subcontractor=self.bom.subcontractor)

        # 1. Create work orders from operations (skipped when subcontracted —
        #    the vendor performs the labor, not internal work centers).
        if not subcontracted:
            await self._create_work_orders()

        # 2. Component supply. Confirming the picking chain reserves the stock that is
        #    there and procures only the shortfall — including the child MOs for
        #    components made in-house. There is deliberately no separate "component has
        #    a BoM, so make it" step: that would be a second, un-netted supply leg,
        #    ordering a full-quantity child MO alongside the netted one and building
        #    components already sitting on the shelf.
        await self._create_picking_transfer()

        await self.update(state="Confirmed")

    async def _mo_qty_in_bom_uom(self):
        """The MO's output quantity expressed in the BoM's UoM.

        The quantity is entered in the MO's UoM, which may differ from the BoM's
        (e.g. produce in dozens against a BoM defined per unit). Component demand and
        operation scaling are relative to one BoM batch, so convert before dividing by
        the BoM quantity. Falls back to the raw quantity when either UoM is unset or the
        two already match.

        Not rounded: this is a ratio, not a quantity anyone picks. One unit is 0.0833 of a
        dozen, and rounding it to the dozen's 0.01 first scaled every component by 0.08 —
        each component's own unit rounds its need afterwards (`BomLine.required_qty`)."""
        await self.fetch_related("uom", "bom")
        await self.bom.fetch_related("uom")
        qty = self.quantity or 1.0
        if self.uom and self.bom.uom and self.uom.id != self.bom.uom.id:
            return await self.uom.convert(qty, self.bom.uom, round_result=False)
        return qty

    async def _expand_bom_lines(self):
        """Expand BOM lines into ManufacturingOrderLines."""
        MOLine = get_model("ManufacturingOrderLine")

        bom_qty = self.bom.quantity or 1.0
        ratio = (await self._mo_qty_in_bom_uom()) / bom_qty

        lines_data = []
        for bom_line, component in await self.bom.lines_for(self.product_variant_id):
            if bom_line.is_byproduct:
                continue

            lines_data.append(
                {
                    "manufacturing_order": self,
                    "product_variant": component,
                    "quantity": bom_line.required_qty(ratio),
                    "uom": bom_line.uom_id,
                    # Carry the BoM's operation assignment so the component can be
                    # attributed to the work order that consumes it.
                    "operation": bom_line.operation_id,
                }
            )

        if lines_data:
            await MOLine.create(lines_data)

    async def _create_work_orders(self):
        """Create WorkOrders from BOM operations."""
        env = env_ctx.get()
        WorkOrder = get_model("WorkOrder")

        await self.bom.fetch_related("operations")
        operations = self.bom.operations or []

        if not operations:
            return

        # Operation durations are defined per BoM batch, so scale by the output
        # quantity expressed in the BoM's UoM (not the MO's, which may differ).
        qty_in_bom_uom = await self._mo_qty_in_bom_uom()

        # A draft order raised on the form already carries its routing — the `bom`
        # ui-effect plans it so the operations can be reviewed before committing
        # (see `_plan_work_orders`). Promote what is there instead of building a
        # duplicate set; only an order created without the form (import, API, a
        # child MO) arrives here with nothing planned.
        await self.fetch_related("work_orders")
        planned = [wo for wo in (self.work_orders or []) if wo.state == "Draft"]
        if planned:
            await WorkOrder.update(planned, state="Pending")
            by_operation = {op.id: op for op in operations}
            for wo in planned:
                op = by_operation.get(wo.bom_operation_id)
                if op and op.worksheet_document and not wo.worksheet_document:
                    dup_id = await self._snapshot_worksheet_document(op, wo)
                    if dup_id:
                        await wo.with_ctx(_from_calculate_cascade=True).update(
                            worksheet_document=dup_id
                        )
            by_operation_id = {wo.bom_operation_id: wo for wo in planned}
            await self._link_work_order_dependencies(operations, by_operation_id)
            await self._link_work_order_alternatives(operations, by_operation_id)
            return

        wo_data = []
        for op in sorted(operations, key=lambda o: o.sequence):
            await op.fetch_related("work_center")
            wo_data.append(
                {
                    "manufacturing_order": self,
                    "name": op.name,
                    "sequence": op.sequence,
                    "work_center": op.work_center,
                    "bom_operation": op,
                    "expected_duration": op.get_total_duration(qty_in_bom_uom),
                    "quantity": self.quantity,
                    # Snapshot the routing operation's instructions onto the order. Text copies
                    # directly; the document is duplicated after insert (needs the WO id).
                    "worksheet": op.worksheet or None,
                }
            )

        if wo_data:
            work_orders = await WorkOrder.create(wo_data)
            # Snapshot each operation's worksheet document onto its work order (an
            # independent Attachment row over the same content-addressed file, so a later
            # change to the operation's document can't disturb this order's copy).
            ordered_operations = sorted(operations, key=lambda o: o.sequence)
            for wo, op in zip(work_orders, ordered_operations):
                if op.worksheet_document:
                    dup_id = await self._snapshot_worksheet_document(op, wo)
                    if dup_id:
                        await wo.with_ctx(_from_calculate_cascade=True).update(
                            worksheet_document=dup_id
                        )
            by_operation_id = {op.id: wo for wo, op in zip(work_orders, ordered_operations)}
            await self._link_work_order_dependencies(operations, by_operation_id)
            await self._link_work_order_alternatives(operations, by_operation_id)

    async def routing_graph(cls, work_orders):
        """``{work_order_id: [ids it waits for]}`` for one order's operations.

        A routing that declares nothing is a straight line — operation after operation
        in sequence, which is what almost every routing is and what every order raised
        before dependencies existed means. A routing that declares ANY dependency is
        read as the graph it drew: operations naming no predecessor are starting points
        and may run at the same time.

        Deriving the fallback from the operations themselves, rather than from a flag on
        the order, is what makes the two impossible to disagree — there is no state in
        which a routing is marked sequential while its operations describe a graph.
        """
        declared = {}
        anything_declared = False
        for work_order in work_orders:
            await work_order.fetch_related("blocked_by")
            predecessor_ids = [p.id for p in (work_order.blocked_by or [])]
            declared[work_order.id] = predecessor_ids
            if predecessor_ids:
                anything_declared = True

        if anything_declared:
            return declared

        graph = {}
        previous = None
        for work_order in sorted(work_orders, key=lambda w: (w.sequence, w.id)):
            graph[work_order.id] = [previous.id] if previous is not None else []
            previous = work_order
        return graph

    @staticmethod
    def topological_order(work_orders, graph):
        """`work_orders` sorted so nothing comes before what it waits for.

        Ties keep sequence order, so a graph that happens to be a straight line is
        placed in exactly the order a sequential routing would be. A dependency on an
        operation outside the set (a cancelled one, say) is ignored rather than
        blocking the rest.
        """
        by_id = {wo.id: wo for wo in work_orders}
        ordered, placed, on_path = [], set(), set()

        def visit(work_order_id):
            if work_order_id in placed or work_order_id in on_path:
                return
            on_path.add(work_order_id)
            for predecessor_id in graph.get(work_order_id, ()):
                if predecessor_id in by_id:
                    visit(predecessor_id)
            on_path.discard(work_order_id)
            placed.add(work_order_id)
            ordered.append(by_id[work_order_id])

        for work_order in sorted(work_orders, key=lambda w: (w.sequence, w.id)):
            visit(work_order.id)
        return ordered

    async def _link_work_order_dependencies(self, operations, work_order_by_operation):
        """Copy the routing's dependency graph onto this order's operations.

        Copied rather than read through to the bill, because the bill can be edited
        while an order is running: what an order waits for is what the routing said
        when it was released, not what somebody changed it to afterwards.
        """
        for operation in operations:
            await operation.fetch_related("blocked_by")
            if not operation.blocked_by:
                continue
            work_order = work_order_by_operation.get(operation.id)
            if not work_order:
                continue
            predecessor_ids = [
                work_order_by_operation[blocker.id].id
                for blocker in operation.blocked_by
                if blocker.id in work_order_by_operation
            ]
            if predecessor_ids:
                await work_order.update(blocked_by=[["link", predecessor_ids]])

    async def _link_work_order_alternatives(self, operations, work_order_by_operation):
        """Carry each operation's interchangeable machines onto its work order."""
        for operation in operations:
            await operation.fetch_related("alternative_work_centers")
            if not operation.alternative_work_centers:
                continue
            work_order = work_order_by_operation.get(operation.id)
            if not work_order:
                continue
            await work_order.update(
                alternative_work_centers=[
                    ["link", [wc.id for wc in operation.alternative_work_centers]]
                ]
            )

    @staticmethod
    async def _snapshot_worksheet_document(operation, work_order):
        """Duplicate an operation's worksheet-document attachment onto a work order.

        Attachments are content-addressed (keyed by checksum) and the filestore is
        refcounted, so this inserts a NEW attachment row pointing at the SAME physical file
        — no bytes copied — owned by (WorkOrder, id, worksheet_document). The order's copy is
        then independent of any later change to the operation's document."""
        Attachment = get_model("Attachment")
        src = await Attachment.filter(id=operation.worksheet_document).first()
        if not src:
            return None
        dup = await Attachment.create(
            name=src.name,
            checksum=src.checksum,
            filepath=src.filepath,
            mimetype=src.mimetype,
            file_size=src.file_size,
            is_public=src.is_public,
            model="WorkOrder",
            record=work_order.id,
            field="worksheet_document",
        )
        return dup.id

    async def _component_demand(self, line):
        """What this line asks the warehouse for: `[(variant, qty, uom), …]`.

        One triple for an ordinary component. For a kit, one per leaf part — a kit holds no
        stock of its own, so the parts are the only thing there is to reserve, pick and
        consume.

        Each triple carries its OWN unit rather than leaving the caller to infer one. A kit's
        parts are not measured in the kit's unit, and a demand row with no unit at all reads
        as blank on the picking and in the produce grid.
        """
        await line.product_variant.fetch_related("product")
        product = line.product_variant.product
        if not product or not product.is_kit:
            return [(line.product_variant, line.quantity, line.uom)]

        Bom = get_model("Bom")
        ProductVariant = get_model("ProductVariant")

        kit_bom = await Bom.find_bom(product=product, product_variant=line.product_variant)
        components = await kit_bom.get_flattened_components(line.product_variant) if kit_bom else None
        if not components:
            # Refuse at confirm rather than hand the warehouse an unfillable demand. Without
            # a bill there is nothing the kit stands for, so the picking would wait forever
            # on a product that cannot be stocked — with nothing on screen saying why.
            raise UserError(
                t(
                    "'{kit}' is a kit with no bill of materials, so there is nothing to "
                    "pick in its place. Give it a bill, or replace it in '{order}'.",
                    kit=product.name,
                    order=self.name,
                )
            )

        # The flattened figures are per ONE kit in the kit product's own unit, so the line's
        # quantity has to arrive in that unit before it multiplies them. A line written in a
        # different unit of the same category (a dozen kits, say) would otherwise explode by
        # its face value and pick a twelfth of the parts.
        await line.fetch_related("uom")
        kit_qty = await line.product_variant.to_stock_uom(line.quantity, line.uom)

        # Each part is demanded in its OWN stocking unit — which is the unit the flattened
        # figures are already expressed in, so the two agree without further conversion.
        leaves = await (
            ProductVariant.filter(id__in=list(components.keys()))
            .prefetch_related("product", "product__uom")
            .all()
        )
        return [
            (leaf, kit_qty * components[leaf.id], leaf.product.uom if leaf.product else None)
            for leaf in leaves
        ]

    async def _create_picking_transfer(self):
        """Build the component-supply transfer chain by walking the warehouse's
        manufacturing route.

        Always creates at least one transfer — even on a Direct warehouse. The transfer
        is the execution engine for component consumption, and its lines appear on the
        MO form after confirm for lot/serial selection.

        The chain's shape comes from the route's steps rather than being hardcoded here,
        so re-pointing a leg (or inserting one) is a configuration change in
        Inventory → Setup → Routes, not a code change.
        """
        await self.fetch_related("lines", "warehouse")

        if not self.lines:
            return

        steps = await self._manufacturing_route_steps("manufacturing_route")

        # Work orders are created before this runs, so a component assigned to an
        # operation can be attributed to the work order that will consume it.
        await self.fetch_related("work_orders")
        wo_by_operation = {
            wo.bom_operation_id: wo for wo in (self.work_orders or []) if wo.bom_operation_id
        }

        # Build the per-component demand once — every leg carries the same demand.
        #
        # A component that is itself a KIT explodes here into what it is made of. A kit is a
        # bundle, never stocked, so demanding one as a unit asks for something that has no
        # stock and can never have any: the picking sits in Waiting forever while the parts
        # it actually needs are never requested. Sales and purchasing already explode at
        # exactly this seam; this is the same expansion, and `get_flattened_components`
        # recurses, so a kit of kits resolves to leaf parts in one step.
        #
        # Deliberately exploded HERE rather than in `_expand_bom_lines`: the order's own
        # component list stays readable as the bill was written ("1 × Starter Kit", not the
        # eight parts inside it), while everything that touches stock — reservation, the
        # produce wizard's consumption grid, the moves — sees the real goods. The wizard
        # builds its grid from the transfer's plans, so the two do not disagree.
        lines_data = []
        for line in self.lines:
            await line.fetch_related("product_variant", "uom", "route", "operation")
            if (line.quantity) <= 0:
                continue

            # Empty for components consumed against the order as a whole.
            work_order = wo_by_operation.get(line.operation_id)

            for variant, qty, uom in await self._component_demand(line):
                lines_data.append(
                    {
                        "product_variant": variant,
                        "planned_qty": qty,
                        "uom": uom,
                        "route": line.route,
                        "work_order": work_order,
                    }
                )

        if not lines_data:
            return

        # Work given to an outside assembler travels one hop further than work done
        # here: the components go to THEIR site first, and are only consumed when they
        # actually build. Both halves are ordinary legs of the same chain — the last
        # route step is reused for each, with one endpoint re-pointed — so the resupply
        # is a real transfer the warehouse picks, packs and ships, and the consumption
        # stays where every other order records it.
        subcontract_location = await self._subcontracting_location()

        # On a multi-step warehouse the legs that bring components to production move
        # only what is not already there: components lying FREE at the consuming leg's
        # source count first. The common source of them is a run produced in part — its
        # staging legs moved the whole quantity, only part was consumed, and the balance
        # stays in Pre-Production, released because its order is done. The backorder for
        # that balance used to stage everything again from stock and strand the staged
        # units. The consuming leg still carries the order's full demand: it is the
        # order's, not whatever the leg before it moved (see
        # `TransferMrp._promote_follower`).
        staging_lines = lines_data
        if len(steps) > 1 and not subcontract_location:
            staging_lines = await self._unstaged_demand(steps[-1], lines_data)
            if not staging_lines:
                # Everything is already where production takes it from.
                steps = steps[-1:]

        transfers = []
        previous_transfer = None
        for index, step in enumerate(steps):
            is_last = index == len(steps) - 1
            transfer = await step.create_transfer(
                origin_transfer=previous_transfer,
                lines_data=lines_data if is_last else staging_lines,
                scheduled_date=self.scheduled_start,
                # Each manufacturing order gets its own chain — merging demand from
                # several orders into one leg would make consumption unattributable.
                merge=False,
                origin=self.name if previous_transfer is None else None,
                dest_location_override=(
                    subcontract_location if (is_last and subcontract_location) else None
                ),
            )
            transfers.append(transfer)
            previous_transfer = transfer

        if subcontract_location:
            # The consuming leg: out of the vendor's hands and into production. Held at
            # chain_state "Pending" behind the leg that ships to them, which is the
            # constraint stated exactly — nothing can be consumed at a subcontractor
            # before it has been sent there.
            transfer = await steps[-1].create_transfer(
                origin_transfer=previous_transfer,
                lines_data=lines_data,
                scheduled_date=self.scheduled_start,
                merge=False,
                source_location_override=subcontract_location,
            )
            transfers.append(transfer)
            previous_transfer = transfer

        head = transfers[0]
        tail = transfers[-1]

        # Link the CONSUMING leg's plans to this MO — they are the per-component demand
        # on the Components tab and the rows the Produce wizard writes consumption onto.
        # On a multi-step chain the earlier legs repeat the same demand but are staging
        # moves, so surfacing them too would duplicate every component row.
        TransferPlan = get_model("TransferPlan")
        for plan in await TransferPlan.filter(transfer=tail).all():
            await plan.update(manufacturing_order=self)

        # Link the chain to this order BEFORE confirming it. Confirming the head is what
        # procures the "On Demand" components, and the child MO that procurement raises has
        # to be pegged back to this order — which it resolves through `picking_transfer`
        # (see TransferMrp._procure_manufacture_mo_create_vals). Linking afterwards left
        # the child MO an orphan.
        # Its component demand competes for stock at the order's own priority.
        if self.priority:
            await get_model("Transfer").update(transfers, priority=self.priority)
        await self.update(picking_transfer=head, component_transfer=tail)

        # Confirm the head (reserves stock, creates transfer lines, procures the shortfall
        # of On-Demand components). Downstream legs are chain_state="Pending" and are
        # released as each upstream leg is validated.
        await head.action_confirm()

        # The staged units this order was netted against are HELD for it now, not when
        # its staging legs finish. Counted but left free, a second order confirmed in the
        # meantime counted the same units too and staged nothing for them — two orders
        # owed by one pile. The consuming leg waits for its predecessor as before; this
        # only explodes its plans now, through the ordinary reservation path, so what is
        # free at its source (exactly what the netting counted) is reserved to it. When
        # the staging legs finish, the leg is released and re-reserved as any follower is.
        netted_any = sum(d["planned_qty"] for d in staging_lines) < sum(
            d["planned_qty"] for d in lines_data
        ) - 1e-9
        if len(transfers) > 1 and netted_any:
            TransferPlan = get_model("TransferPlan")
            for plan in await TransferPlan.filter(transfer=tail.id).order_by("id ASC").all():
                await plan.explode(allow_partial=True)

        await self._link_chain_lines(head)

    async def _unstaged_demand(self, consuming_step, lines_data):
        """`lines_data` less what is already free at the consuming leg's source — what
        the staging legs still have to bring there. Lines fully covered drop out; several
        lines of one component share what is there, in order."""
        await consuming_step.fetch_related("source_location")
        location = consuming_step.source_location
        if not location:
            return lines_data
        StockReservation = get_model("StockReservation")
        free_by_variant = {}
        remaining = []
        for data in lines_data:
            variant = data["product_variant"]
            if variant.id not in free_by_variant:
                free_by_variant[variant.id] = await StockReservation.get_available_quantity(
                    variant, location)
            free = free_by_variant[variant.id]
            # Free stock is counted in the product's unit; the demand in its line's.
            await variant.fetch_related("product", "product__uom")
            product_uom = variant.product.uom
            line_uom = data.get("uom")
            converts = bool(line_uom and product_uom and line_uom.id != product_uom.id)
            free_in_line_uom = (
                await product_uom.convert(free, line_uom, round_result=False) if converts else free
            )
            covered = min(free_in_line_uom, data["planned_qty"])
            used = await line_uom.convert(covered, product_uom, round_result=False) if converts else covered
            free_by_variant[variant.id] = max(0.0, free - used)
            still_needed = data["planned_qty"] - covered
            if still_needed > 1e-9:
                remaining.append({**data, "planned_qty": still_needed})
        return remaining

    async def _subcontracting_location(self):
        """The vendor's site when this order was given out, else nothing."""
        if not self.subcontractor_id:
            return None
        await self.fetch_related("warehouse")
        Location = get_model("Location")
        return await Location.resolve_subcontracting(self.subcontractor_id, self.warehouse)

    async def delivers_own_finished_goods(self):
        """Whether producing this order is also what brings the finished goods in.

        True for everything built here, and for work given out that nobody has raised a
        purchase order for. False when a purchase receipt delivers them — the vendor
        hands the goods over on their own document, and booking them twice would invent
        stock. The purchasing bridge owns that answer because it owns the link; mrp on
        its own has no way for the question to be anything but yes.
        """
        return True

    async def _manufacturing_route_steps(self, route_field):
        """Resolve a manufacturing route for this MO's warehouse and return its steps.

        `route_field` is "manufacturing_route" (components) or "finished_goods_route".
        """
        # Resolve the warehouse here rather than relying on the caller: this runs from
        # action_confirm (which prefetches it) AND from the Produce wizard, which loads
        # the order for consumption and has no reason to know a route lookup needs it.
        await self.fetch_related("warehouse")
        warehouse = self.warehouse
        if not warehouse:
            raise UserError(
                t("Manufacturing order {name} has no warehouse, so its transfers cannot be built.", name=self.name)
            )

        if route_field == "manufacturing_route":
            route = await warehouse.get_manufacturing_route()
            label = t("component supply")
        else:
            route = await warehouse.get_finished_goods_route()
            label = t("finished goods")

        if not route:
            raise UserError(
                t(
                    "Warehouse '{warehouse}' has no {label} route, so {name} cannot be processed. "
                    "Re-save the warehouse to regenerate its manufacturing routes.",
                    warehouse=warehouse.name,
                    label=label,
                    name=self.name,
                )
            )

        await route.fetch_related("steps")
        steps = sorted(route.steps or [], key=lambda s: s.sequence)
        if not steps:
            raise UserError(
                t(
                    "Route '{route}' has no steps, so {name} cannot be processed. "
                    "Re-save the warehouse to regenerate its manufacturing routes.",
                    route=route.name,
                    name=self.name,
                )
            )
        return steps

    async def _link_chain_lines(self, head):
        """Attribute every transfer line in a chain to this MO, so the Components tab and
        component traceability see the whole chain rather than just its head."""
        TransferLine = get_model("TransferLine")
        current = head
        while current:
            for tl in await TransferLine.filter(transfer=current).all():
                await tl.update(manufacturing_order=self)
            await current.fetch_related("next_transfers")
            nexts = current.next_transfers or []
            current = nexts[0] if nexts else None

    async def finished_goods_destination(self):
        """Where goods coming off the production floor physically land.

        On a Direct warehouse that is stock itself; on a two-step warehouse it is the
        Post-Production holding area, and `_route_finished_goods` then carries them the
        rest of the way. Read from the route's first step so re-pointing the route moves
        production output with it.
        """
        steps = await self._manufacturing_route_steps("finished_goods_route")
        await steps[0].fetch_related("dest_location")
        return steps[0].dest_location

    async def _route_finished_goods(self, lines_data):
        """Carry produced goods along the finished-goods route beyond its first hop.

        The Produce wizard records goods coming off the floor as a direct move into the
        route's first destination. On a Direct warehouse that IS stock, so there is
        nothing further to do. On a two-step warehouse they land in Post-Production and
        this creates the transfer that stores them into stock — previously missing
        entirely, which is why "two-step finished goods" had no effect on output.
        """
        if not lines_data:
            return None

        steps = await self._manufacturing_route_steps("finished_goods_route")
        if len(steps) < 2:
            return None

        transfers = []
        previous_transfer = None
        for step in steps[1:]:
            transfer = await step.create_transfer(
                origin_transfer=previous_transfer,
                lines_data=lines_data,
                scheduled_date=self.scheduled_end or self.scheduled_start,
                merge=False,
                origin=self.name if previous_transfer is None else None,
            )
            transfers.append(transfer)
            previous_transfer = transfer

        head = transfers[0]
        await head.action_confirm()
        await self._link_chain_lines(head)

        # A partial production run produces its own storing chain; the MO points at the
        # first so the smart button and cancellation can walk from there.
        await self.fetch_related("finished_transfer")
        if not self.finished_transfer:
            await self.update(finished_transfer=head)
        return head

    # =========================================================================
    # WHAT AN ORDER CONSUMED AND MADE — by lot/serial, read from the stock ledger
    # =========================================================================
    # One answer each, for everything that asks: the genealogy tree (Made From / Where
    # Used) and the unbuild order (which lots a tracked component goes back to). Both
    # used to read lot links off the order's component lines, which production never
    # writes — so a real run left the tree empty and nothing said so.

    async def component_location(self):
        """Where this order's components physically sit when they are consumed.

        The source of the chain's final leg: stock on a Direct warehouse, the staging
        area (Pre-Production) on a multi-step one. Measuring against the order's own
        `source_location` instead would look for already-staged components back in
        stock. One answer for every caller — the Produce panel's on-hand figures and
        its shortage check, and where a scrap raised from the order takes stock from.
        """
        await self.fetch_related(
            "picking_transfer", "component_transfer", "source_location",
            "picking_transfer__source_location", "component_transfer__source_location",
        )
        return self.loaded_component_location()

    def loaded_component_location(self):
        """`component_location` for an order whose transfers' source locations are already
        loaded — so a page of records reaching many orders (a page of scrap orders) loads
        them once per level and asks each order the same question."""
        consuming = self.component_transfer or self.picking_transfer
        if not consuming:
            return self.source_location
        return consuming.source_location or self.source_location

    async def consumed_lots(self):
        """[(lot, qty, variant, uom)] — the tracked components this order consumed.

        Read off the consuming leg of its component chain (the transfer that lands
        components in Production), where both the Produce panel and a work order write
        what was actually used, lot by lot.
        """
        await self.fetch_related("component_transfer", "picking_transfer")
        consuming = self.component_transfer or self.picking_transfer
        if not consuming:
            return []
        TransferLine = get_model("TransferLine")
        lines = (
            await TransferLine.filter(transfer=consuming.id, lot__isnull=False, done_qty__gt=0)
            .prefetch_related("lot", "product_variant", "uom")
            .order_by("id ASC")
            .all()
        )
        return [(line.lot, line.done_qty, line.product_variant, line.uom) for line in lines]

    async def produced_lots(self):
        """[(lot, qty, variant, uom)] — the lots and serials this order produced (its
        product and any by-products), as recorded by the moves out of its Production
        location."""
        if not self.production_location_id:
            return []
        TransferMove = get_model("TransferMove")
        moves = (
            await TransferMove.filter(
                origin=self.name, location_from=self.production_location_id, lot__isnull=False
            )
            .prefetch_related("lot", "product_variant", "uom")
            .order_by("id ASC")
            .all()
        )
        return [(move.lot, move.quantity, move.product_variant, move.uom) for move in moves]

    async def material_variant_ids(self):
        """The variants a scrap raised against this order can be of.

        While it runs: what it makes, what it consumes, and what its bill gives off as
        by-products. Once Done, only what it made — its product and by-products. Its
        components were consumed by the run, so a component still on the shelf is
        ordinary stock that no longer has anything to do with this order.
        """
        await self.fetch_related("lines", "bom")
        ids = {self.product_variant_id}
        done = self.state == "Done"
        if not done:
            ids.update(line.product_variant_id for line in self.lines or [])
        if self.bom:
            ids.update(
                component.id
                for line, component in await self.bom.lines_for(self.product_variant_id)
                if line.is_byproduct or not done
            )
        return {i for i in ids if i}

    async def output_location(self):
        """Where what this order produced sits now — where a scrap of its output takes
        stock from.

        Production lands its output at the finished-goods route's first destination. On
        a Direct warehouse that is stock and the story ends there; on a two-step one it
        is the holding area, and the output moves on with each leg of the storing chain
        that has been validated.
        """
        await self.fetch_related("finished_transfer", "finished_transfer__source_location")
        if not self.finished_transfer:
            return await self.finished_goods_destination()
        location = self.finished_transfer.source_location
        for leg in await self.chain_transfers(self.finished_transfer):
            if leg.state != "Done":
                break
            await leg.fetch_related("dest_location")
            location = leg.dest_location or location
        return location

    async def unbuildable_quantities(cls, orders):
        """{order id: quantity still to take apart} — what each of `orders` produced less
        what its Done unbuild orders have taken apart. One query for all of them; the
        one answer behind the unbuild's quantity, its over-unbuild check and the order's
        Unbuild button."""
        orders = [order for order in orders if order and order.id]
        ids = [order.id for order in orders]
        unbuilt = {}
        if ids:
            rows = (
                await get_model("UnbuildOrder")
                .filter(manufacturing_order__in=ids, state="Done")
                .values("manufacturing_order", "quantity")
                .all()
            )
            for row in rows:
                order_id = row["manufacturing_order"]
                unbuilt[order_id] = unbuilt.get(order_id, 0.0) + row["quantity"]
        return {
            order.id: order.qty_produced - unbuilt.get(order.id, 0.0) for order in orders
        }

    async def produced_lot_ids(self):
        """The ids of the lots and serials this order produced — the one answer behind the
        unbuild's and the scrap's lot checks and the unbuild's lot picker."""
        ids = {lot.id for lot, _qty, _variant, _uom in await self.produced_lots()}
        if self.lot_id:
            ids.add(self.lot_id)
        return ids

    async def producing_order(cls, lot):
        """The manufacturing order that produced `lot`, or None — the order whose
        production move brought it out of a Production location."""
        TransferMove = get_model("TransferMove")
        move = (
            await TransferMove.filter(lot=lot.id, location_from__location_type="Production")
            .prefetch_related("location_from")
            .order_by("id ASC")
            .first()
        )
        if not move or not move.origin:
            return None
        return await cls.filter(name=move.origin, production_location=move.location_from_id).first()

    async def consuming_orders(cls, lot):
        """Every manufacturing order that consumed `lot` as a component."""
        TransferLine = get_model("TransferLine")
        lines = await TransferLine.filter(lot=lot.id, done_qty__gt=0).all()
        transfer_ids = sorted({line.transfer_id for line in lines if line.transfer_id})
        if not transfer_ids:
            return []
        return (
            await cls.filter(
                Q(component_transfer__in=transfer_ids)
                | (Q(component_transfer__isnull=True) & Q(picking_transfer__in=transfer_ids))
            )
            .order_by("id ASC")
            .all()
        )

    async def chain_transfers(self, head):
        """Every transfer from `head` to the tail of its chain, in travel order."""
        chain = []
        current = head
        while current:
            chain.append(current)
            await current.fetch_related("next_transfers")
            nexts = current.next_transfers or []
            current = nexts[0] if nexts else None
        return chain

    async def _active_component_leg(self):
        """The leg of the component chain reservation currently acts on.

        A chain moves one hop at a time: legs behind the front are Done, legs ahead of
        it sit at chain_state "Pending" until their predecessor is validated. So exactly
        one leg is live — on a Direct warehouse that is the single picking transfer, on
        a multi-step one it is whichever staging leg is currently pulling stock.
        """
        await self.fetch_related("picking_transfer")
        if not self.picking_transfer:
            return None
        for leg in await self.chain_transfers(self.picking_transfer):
            if leg.state in ["Done", "Cancelled"] or leg.chain_state == "Pending":
                continue
            return leg
        return None

    async def _require_active_component_leg(self):
        leg = await self._active_component_leg()
        if not leg:
            raise UserError(
                t(
                    "{name} has no component transfer waiting on stock, so there is "
                    "nothing to reserve or release.",
                    name=self.name,
                )
            )
        return leg

    async def action_reserve_stock(self):
        """Set aside on-hand components for this order.

        The MO-level equivalent of a transfer's Reserve Stock: an order left short can
        be re-tried from the order itself once stock arrives, instead of drilling into
        the component picking. Reservation itself belongs to the transfer — this routes
        to the live leg and re-reads availability afterwards.

        Reports what the click did in this order's own vocabulary ("components", not the
        transfer's "lines"). The counts ARE the message: which components are still short
        is what the Components list shows, on every row, and it survives a refresh.
        """
        leg = await self._require_active_component_leg()
        outcome = await leg.reserve_available_stock()
        if not outcome.get("applicable"):
            return None

        total, covered, short = outcome["total"], outcome["covered"], outcome["short"]
        if not short:
            return {
                "type": "notify",
                "color": "green",
                "title": t("Components reserved"),
                "message": t_plural("All {total} component is reserved.",
                                    "All {total} components are reserved.", count=total, total=total),
            }

        if outcome["newly_reserved"]:
            message = t_plural(
                "Reserved {covered} of {total} component. {short} still awaiting stock.",
                "Reserved {covered} of {total} components. {short} still awaiting stock.",
                count=total,
                covered=covered,
                total=total,
                short=short,
            )
        else:
            message = t_plural(
                "No more stock could be reserved. {short} of {total} component is "
                "still awaiting stock.",
                "No more stock could be reserved. {short} of {total} components are "
                "still awaiting stock.",
                count=total,
                short=short,
                total=total,
            )
        return {
            "type": "notify",
            "color": "orange",
            "title": t("Partly reserved") if covered else t("Nothing reserved"),
            "message": message + leg.lot_blocked_hint(outcome),
        }

    async def action_unreserve_stock(self):
        """Release the components held for this order back to available stock."""
        leg = await self._require_active_component_leg()
        await leg.action_unreserve_stock()
        # Releasing stock is a significant, invisible-from-here change: the components
        # go back on the shelf for other orders. Say so, rather than leaving the button
        # looking like it did nothing.
        return {
            "type": "notify",
            "color": "blue",
            "title": t("Components released"),
            "message": t("The components held for this order are available again."),
        }

    async def action_start(self):
        """Start production."""
        if self.state != "Confirmed":
            raise UserError("Only confirmed manufacturing orders can be started.")

        updates = {"state": "In Progress", "actual_start": utc_now()}
        await self.update(**updates)

        # Auto-start first work order
        await self.fetch_related("work_orders")
        work_orders = sorted(
            [wo for wo in (self.work_orders or []) if wo.state == "Pending"],
            key=lambda wo: wo.sequence,
        )
        if work_orders:
            await work_orders[0].action_start()

    async def action_produce(self):
        """Open the produce wizard."""
        if self.state not in ["In Progress", "Confirmed"]:
            raise UserError("Only confirmed or in-progress orders can be produced.")

        return {
            "type": "wizard",
            "model": "ProduceWizard",
            "title": "Produce",
            "ctx": {
                "active_id": self.id,
                "default_manufacturing_order": self.id,
            },
        }

    async def _create_backorder(self, produced_qty):
        """Create a backorder for remaining quantity."""
        env = env_ctx.get()
        MO = get_model("ManufacturingOrder")

        remaining = (self.quantity) - produced_qty
        if remaining <= 0:
            return

        # Resolve everything the backorder copies here rather than relying on the caller
        # to have fetched it. Production is recorded from several doors — the wizard, a
        # programmatic backflush, and the receipt of a subcontractor's delivery — and
        # only one of them had reason to know that building a backorder reads the
        # order's warehouse and locations.
        await self.fetch_related(
            "uom",
            "product_variant",
            "bom",
            "warehouse",
            "production_location",
            "source_location",
            "dest_location",
        )

        # Carry any demand-link fields (e.g. sale_mrp's sale_order) onto the
        # backorder so producing it still releases the originating deliveries.
        extra_vals = await self._backorder_mo_create_vals()

        backorder = await MO.create(
            product_variant=self.product_variant,
            bom=self.bom,
            quantity=remaining,
            uom=self.uom,
            warehouse=self.warehouse,
            production_location=self.production_location,
            source_location=self.source_location,
            dest_location=self.dest_location,
            scheduled_start=self.scheduled_start,
            # The remainder is owed on the same date as the part already produced —
            # dropping it would make the balance look like it belongs to nobody.
            date_deadline=self.date_deadline,
            backorder_of=self,
            origin=self.origin or self.name,
            **extra_vals,
        )

        await backorder.fetch_related("bom")
        await backorder._expand_bom_lines()
        # What this order was making for others, beyond what it made, the backorder makes.
        await get_model("SupplyAssignment").carry_to_backorder(
            "supply_manufacturing_order", self.id, backorder.id,
            {self.product_variant_id: await self._in_product_uom(produced_qty)},
        )
        await backorder.action_confirm()

    async def _in_product_uom(self, quantity):
        """A quantity of this order's product, from the order's unit into the product's."""
        await self.fetch_related("uom", "product_variant", "product_variant__product", "product_variant__product__uom")
        product_uom = self.product_variant.product.uom
        if self.uom and product_uom and self.uom.id != product_uom.id:
            return await self.uom.convert(quantity, product_uom)
        return quantity

    async def _hand_out_production(self, quantity):
        """The goods this order just made go to the orders waiting on them: those it was
        made for first, then everyone else in turn (SupplyAssignment.hand_out). When they
        land somewhere stock cannot be reserved from yet (a post-production leg), they are
        handed out again when that leg reaches stock."""
        await get_model("SupplyAssignment").hand_out(
            Q(supply_manufacturing_order=self.id),
            {self.product_variant_id: await self._in_product_uom(quantity)},
        )

    async def _backorder_mo_create_vals(self):
        """Extension hook: extra field values copied onto a production backorder MO.

        Bridge modules override this to propagate demand links (e.g. sale_mrp
        copies `sale_order`) so a backorder MO still releases the originating
        sale order's deliveries when it is produced.

        mrp's own case is the parent link: a sub-assembly produced short leaves a
        backorder for the balance, and that balance is still owed to the same parent
        order. Dropping the peg here would strand the remainder — the parent's
        components would never be released when it finally completes.
        """
        await self.fetch_related("parent_manufacturing_order")
        if self.parent_manufacturing_order:
            return {"parent_manufacturing_order": self.parent_manufacturing_order.id}
        return {}

    async def action_cancel(self):
        """Cancel the manufacturing order and its child MOs."""
        # The supply it promised leaves the Replenishment screen's projection (queued, so it
        # runs after this commits and not at all if it fails).
        await get_model("ReplenishmentNeed").queue_refresh([self.product_variant_id])
        if self.state == "Done":
            raise UserError("Cannot cancel a completed manufacturing order.")

        # Cancel child manufacturing orders first
        await self.fetch_related("child_manufacturing_orders")
        for child_mo in self.child_manufacturing_orders or []:
            if child_mo.state not in ["Done", "Cancelled"]:
                await child_mo.action_cancel()

        # Cancel every leg of both chains. Cancelling only the head left the staging and
        # storing legs of a multi-step warehouse open, holding reservations for an order
        # that will never run.
        await self.fetch_related("picking_transfer", "finished_transfer")
        for head in (self.picking_transfer, self.finished_transfer):
            if not head:
                continue
            for transfer in await self.chain_transfers(head):
                if transfer.state not in ["Done", "Cancelled"]:
                    await transfer.action_cancel()

        # Nothing this order was going to make is coming now.
        await get_model("SupplyAssignment").cancel_for(Q(supply_manufacturing_order=self.id))

        # Cancel work orders
        await self.fetch_related("work_orders")
        for wo in self.work_orders or []:
            if wo.state not in ["Done", "Cancelled"]:
                await wo.action_cancel()

        await self.update(state="Cancelled")

    async def action_draft(self):
        """Reset to draft."""
        if self.state != "Cancelled":
            raise UserError("Only cancelled manufacturing orders can be reset to draft.")
        await self.update(state="Draft")

    async def action_scrap(self):
        """Open a new scrap for this order, unsaved, with the order filled in.

        While the order runs, what gets damaged is almost always a component, on the shelf
        the order consumes from. Once it is Done, its components are consumed and only
        what it made is left — the finished product and its by-products, wherever the
        output now sits. A scrap raised by any other path resolves the same location from
        the order (`ScrapOrderMrp.compute_source_location`); leaving the form saves nothing.
        """
        if self.state not in ["Confirmed", "In Progress", "Done"]:
            raise UserError(
                t("Only a confirmed, in-progress or done manufacturing order can be scrapped from.")
            )
        ctx = {"default_manufacturing_order": self.id}
        if self.state == "Done":
            location = await self.output_location()
            # What a done order has left to scrap is what it made; the finished product
            # is by far the likeliest, so it is named rather than left blank.
            ctx["default_product_variant"] = self.product_variant_id
        else:
            location = await self.component_location()
        if location:
            ctx["default_source_location"] = location.id
        return await get_action(
            identifier="scrap_order_action", model="ScrapOrder", record_id="new", ctx=ctx
        )

    async def action_unbuild(self):
        """Open a new unbuild order taking this order's output apart, unsaved.

        The unbuild resolves its product, variant, bill, unit, lot and quantity from the
        order it names (`UnbuildOrder.compute_from_order`), so naming the order is all
        this has to do — the same answer as picking the order on the unbuild form.
        """
        if self.state != "Done":
            raise UserError(t("Only a done manufacturing order can be unbuilt."))
        remaining = (await self.unbuildable_quantities([self]))[self.id]
        await self.fetch_related("uom")
        rounding = (self.uom.rounding if self.uom else None) or 1e-6
        if remaining <= rounding / 2:
            raise UserError(
                t("Everything {order} produced has already been unbuilt.", order=self.name)
            )
        return await get_action(
            identifier="unbuild_order_action",
            model="UnbuildOrder",
            record_id="new",
            ctx={"default_manufacturing_order": self.id},
        )

    async def action_view_picking(self):
        """Navigate to this order's transfers.

        A Direct warehouse has exactly one, so open it straight in the form. A
        multi-step warehouse has a chain per direction — open the list instead, so the
        staging legs are visible rather than hidden behind the head.
        """
        transfer_ids = await self._all_transfer_ids()
        if not transfer_ids:
            raise UserError(t("No transfers are linked to {name} yet.", name=self.name))

        if len(transfer_ids) == 1:
            return await get_action(model="Transfer", record_id=transfer_ids[0])

        return await get_action(
            identifier="transfer_action",
            global_filter=f"Q(id__in={transfer_ids})",
        )

    async def _all_transfer_ids(self):
        """Ids of every transfer in this MO's component and finished-goods chains."""
        await self.fetch_related("picking_transfer", "finished_transfer")
        transfer_ids = []
        for head in (self.picking_transfer, self.finished_transfer):
            if head:
                transfer_ids.extend(transfer.id for transfer in await self.chain_transfers(head))
        return transfer_ids

    async def action_view_child_mos(self):
        """View child manufacturing orders."""
        return await get_action(
            identifier="manufacturing_order_action",
            global_filter=f"Q(parent_manufacturing_order__eq={self.id})",
            ctx={"default_parent_manufacturing_order": self.id},
        )

    async def action_view_scraps(self):
        """View scrap orders linked to this MO."""
        return await get_action(
            identifier="scrap_order_action",
            global_filter=f"Q(manufacturing_order__eq={self.id})",
        )

    async def action_view_unbuilds(self):
        """The unbuild orders taking this order's output apart."""
        return await get_action(
            identifier="unbuild_order_action",
            global_filter=f"Q(manufacturing_order__eq={self.id})",
            ctx={"default_manufacturing_order": self.id},
        )

    async def _check_splittable(self):
        if self.state not in ["Confirmed", "In Progress"]:
            raise UserError("Only confirmed or in-progress orders can be split.")
        if self.quantity <= 1:
            raise UserError("Cannot split an order with quantity of 1 or less.")

    async def action_split(self):
        """Ask how much to split off — the Split panel (`SplitOrderWizard`).

        It used to split in half without asking, which is right for exactly one batch
        size; the quantity a planner wants to run separately is theirs to say.
        """
        await self._check_splittable()
        return {
            "type": "wizard",
            "model": "SplitOrderWizard",
            "title": t("Split"),
            "ctx": {"active_id": self.id, "default_manufacturing_order": self.id},
        }

    async def split_off(self, split_qty):
        """
        Split this MO into two: move `split_qty` to a new MO, keep the rest here.

        Only available on Confirmed or In Progress MOs. The new MO is created in Draft
        state for the split-off quantity; this MO's quantity, component demand and work
        orders are scaled down to what it keeps.
        """
        await self._check_splittable()

        original_qty = self.quantity
        if split_qty is None or split_qty <= 0 or split_qty >= original_qty:
            raise UserError(
                t(
                    "The amount to split off must be above zero and below what this order makes ({quantity}).",
                    quantity=f"{original_qty:g}",
                )
            )

        remaining_qty = original_qty - split_qty
        ratio = remaining_qty / original_qty

        env = env_ctx.get()
        MO = get_model("ManufacturingOrder")

        await self.fetch_related(
            "product_variant",
            "bom",
            "warehouse",
            "production_location",
            "source_location",
            "dest_location",
            "lot",
            "parent_manufacturing_order",
            "uom",
        )

        # 1. Create a new MO in Draft for the split-off quantity
        new_mo = await MO.create(
            product_variant=self.product_variant,
            bom=self.bom,
            quantity=split_qty,
            uom=self.uom,
            warehouse=self.warehouse,
            production_location=self.production_location,
            source_location=self.source_location,
            dest_location=self.dest_location,
            lot=self.lot,
            scheduled_start=self.scheduled_start,
            # Splitting a run does not split what it owes: both halves are due when the
            # whole was.
            date_deadline=self.date_deadline,
            parent_manufacturing_order=self.parent_manufacturing_order,
            origin=self.name,
        )

        # Expand BOM into lines for the new MO
        await new_mo.fetch_related("bom")
        await new_mo._expand_bom_lines()

        # 2. Adjust current MO's quantity
        await self.update(quantity=remaining_qty)

        # 3. Proportionally adjust component lines
        #    Rounded UP, as the bill's own lines are (`BomLine.required_qty`): each half
        #    still needs a whole part where the unit cannot be split.
        await self.fetch_related("lines", "lines__uom")
        for line in self.lines or []:
            new_qty = line.quantity * ratio
            if line.uom and new_qty > 0:
                new_qty = line.uom.round_qty(new_qty, method="UP")
            await line.update(quantity=new_qty)

        # 4. Shrink the component demand to match, leg by leg. The DEMAND (each plan's
        #    quantity) is what the order is owed and what the Components tab shows; the
        #    lines below it are only its reservations. Scaling the lines alone left every
        #    component showing — and holding — the whole original quantity, while the
        #    split-off order, once confirmed, reserved its share a second time.
        await self.fetch_related("picking_transfer")
        if self.picking_transfer:
            TransferPlan = get_model("TransferPlan")
            for leg in await self.chain_transfers(self.picking_transfer):
                if leg.state in ["Done", "Cancelled"]:
                    continue
                for plan in await TransferPlan.filter(transfer=leg.id).prefetch_related("uom").all():
                    new_qty = plan.quantity * ratio
                    if plan.uom and new_qty > 0:
                        new_qty = plan.uom.round_qty(new_qty, method="UP")
                    await plan.update(quantity=new_qty)
                    # A leg still waiting on the one before it has nothing exploded yet —
                    # it explodes from the new quantity when its turn comes.
                    if leg.chain_state != "Pending":
                        await plan.release_and_re_explode()

        # 5. Adjust work order quantities and durations
        await self.fetch_related("work_orders")
        for wo in self.work_orders or []:
            new_wo_qty = wo.quantity * ratio
            new_duration = wo.expected_duration * ratio
            await wo.update(quantity=new_wo_qty, expected_duration=new_duration)

        return await get_action(model="ManufacturingOrder", record_id=new_mo.id)

    async def action_merge(cls, records):
        """
        Merge multiple MOs into one.

        All MOs must have the same product, variant, and BOM.
        All must be in Draft state. The first MO becomes the target;
        others are deleted after their quantities are summed.

        Returns the merged (target) MO.
        """
        if not records or len(records) < 2:
            raise UserError("Select at least two manufacturing orders to merge.")

        # Validate all MOs
        for mo in records:
            if mo.state != "Draft":
                raise UserError(t("All manufacturing orders must be in Draft state to merge. {name} is {state}.", name=mo.name, state=mo.state))

        # Fetch related data for comparison
        for mo in records:
            await mo.fetch_related("product_variant", "bom")

        target = records[0]
        for mo in records[1:]:
            if mo.product_variant.id != target.product_variant.id:
                raise UserError("All manufacturing orders must be for the same product variant.")
            if mo.bom.id != target.bom.id:
                raise UserError("All manufacturing orders must use the same Bill of Materials.")

        # Sum quantities and merge into target
        total_qty = sum(mo.quantity for mo in records)

        # The merged run inherits the EARLIEST deadline of the orders going into it.
        # Merging is a convenience, never a renegotiation: whatever the soonest of these
        # was owed by, the combined run is owed by, or merging would quietly extend a
        # commitment somebody made.
        deadlines = [mo.date_deadline for mo in records if mo.date_deadline]
        earliest_deadline = min(deadlines) if deadlines else None

        # Delete the other MOs (they're Draft, no related records to worry about)
        for mo in records[1:]:
            await mo.delete()

        vals = {"quantity": total_qty}
        if earliest_deadline and earliest_deadline != target.date_deadline:
            vals["date_deadline"] = earliest_deadline
        await target.update(**vals)

        return await get_action(model="ManufacturingOrder", record_id=target.id)

    # =========================================================================
    # FINITE CAPACITY SCHEDULING
    # =========================================================================

    async def run_scheduled_planning(cls):
        """
        Cron job: forward-schedule confirmed manufacturing orders against real work
        centre capacity.

        Orders are placed deepest-first, so a sub-assembly is finished before the order
        that consumes it is planned. Within that constraint the incoming order is kept:
        highest priority first, then earliest scheduled start.

        Every work order this pass will place is collected up front and treated as
        unplaced — otherwise each order would dodge the stale bookings of orders that
        are about to move, and the schedule would depend on the order the rows came back
        in. A booking becomes visible the instant its own operation is placed, so
        everything scheduled later plans around it.
        """
        mos = (
            await cls.filter(
                state="Confirmed",
            )
            .order_by("priority DESC", "scheduled_start ASC")
            .all()
        )
        ordered = cls._planning_order(mos)

        pending = set()
        for mo in ordered:
            await mo.fetch_related("work_orders")
            pending.update(
                wo.id for wo in (mo.work_orders or []) if wo.state in _SCHEDULABLE_WO_STATES
            )

        for mo in ordered:
            await mo._schedule_forward(pending_work_order_ids=pending)

    @staticmethod
    def _planning_order(mos):
        """`mos` sorted so every order comes after the orders feeding it.

        A depth-first post-order over the parent links, which handles a chain of any
        depth — splitting the list into "has a parent" and "does not" only ordered two
        levels, so the middle tier of a three-level explosion was planned in whatever
        order the rows arrived. Orders whose parent is outside this set are roots here,
        and a cycle (which the parent link should never form) is stepped over rather
        than followed round.
        """
        by_id = {mo.id: mo for mo in mos}
        children_of = {}
        for mo in mos:
            parent_id = mo.parent_manufacturing_order_id
            if parent_id in by_id:
                children_of.setdefault(parent_id, []).append(mo.id)

        ordered, placed, on_path = [], set(), set()

        def visit(mo_id):
            if mo_id in placed or mo_id in on_path:
                return
            on_path.add(mo_id)
            for child_id in children_of.get(mo_id, ()):
                visit(child_id)
            on_path.discard(mo_id)
            placed.add(mo_id)
            ordered.append(by_id[mo_id])

        for mo in mos:
            visit(mo.id)
        return ordered

    async def _schedule_forward(self, pending_work_order_ids=None, replan_only_ids=None):
        """Forward-schedule this MO's work orders against work centre capacity.

        `pending_work_order_ids` holds the operations this planning pass has not placed
        yet; their existing bookings are ignored so nothing plans around a slot that is
        about to be vacated. Each operation is dropped from the set as it lands, which
        is what makes the next one see it.

        `replan_only_ids` narrows the pass to part of the routing — the tail below an
        operation a planner just dragged. Everything outside the set keeps the dates it
        has and still feeds the ones inside it, both as a predecessor finish time and as
        a booking on its work centre, so a partial re-plan lands on slots the shop can
        actually run. Passing None plans every schedulable operation, which is what
        planning an order from scratch means.
        """
        await self.fetch_related("work_orders")
        all_work_orders = [
            wo for wo in (self.work_orders or []) if wo.state != "Cancelled"
        ]
        graph = await self.routing_graph(all_work_orders)
        if replan_only_ids is None:
            schedulable = [wo for wo in all_work_orders if wo.state in _SCHEDULABLE_WO_STATES]
        else:
            # The caller has already decided what may move — a drag applies its own
            # rule (an operation under way records what happened and is never carried).
            # Re-testing state here would silently drop the Draft operations a board
            # can legitimately drag.
            schedulable = [wo for wo in all_work_orders if wo.id in replan_only_ids]
        work_orders = self.topological_order(schedulable, graph)

        if not work_orders:
            return

        pending = pending_work_order_ids if pending_work_order_ids is not None else set()
        # A single order replanned on its own still has to ignore its own bookings.
        pending.update(wo.id for wo in work_orders)

        # When each operation may begin: after everything feeding it has finished. On a
        # straight-line routing that is simply "after the previous one", which is what
        # the old running cursor computed; on a branching one the cursor was wrong,
        # because it made every operation wait for whichever happened to be placed
        # before it rather than for the work it actually consumes.
        order_start = self.scheduled_start or utc_now()
        being_placed = {wo.id for wo in work_orders}
        finished_at = {}
        for wo in all_work_orders:
            # Anything this pass is not placing is a fixed point: it feeds whatever
            # depends on it and its own dates stand. (For a full pass that is exactly
            # the operations already under way or finished; for a tail re-plan it is
            # also everything upstream of the drag.)
            if wo.id not in being_placed:
                end = wo.scheduled_end
                if end:
                    finished_at[wo.id] = end

        # The order can be finished by an operation this pass never touches — one
        # already done, or one upstream of a re-planned tail — so the end date starts
        # from what is already known rather than from the order's start.
        last_end = max([order_start, *finished_at.values()]) if finished_at else order_start

        for wo in work_orders:
            current_dt = order_start
            for predecessor_id in graph.get(wo.id, ()):
                predecessor_end = finished_at.get(predecessor_id)
                if predecessor_end and predecessor_end > current_dt:
                    current_dt = predecessor_end
            await wo.fetch_related("work_center")
            wc = wo.work_center
            if not wc:
                pending.discard(wo.id)
                finished_at[wo.id] = current_dt
                continue

            # Whichever interchangeable machine can take it soonest. The one the
            # routing names wins a tie, so a shop that declares no alternatives plans
            # exactly as it always did.
            await wo.fetch_related("alternative_work_centers")
            candidates = [wc] + [
                alternative
                for alternative in (wo.alternative_work_centers or [])
                if alternative.id != wc.id
            ]

            best = None
            for candidate in candidates:
                raw_duration = wo.expected_duration
                efficiency = (candidate.time_efficiency or 100.0) / 100.0
                candidate_duration = (
                    raw_duration / efficiency if efficiency > 0 else raw_duration
                )
                candidate_slot = await candidate.find_next_available_slot(
                    after_dt=current_dt,
                    duration_minutes=candidate_duration,
                    ignore_work_order_ids=pending,
                )
                if candidate_slot is None:
                    continue
                if best is None or candidate_slot[0] < best[1][0]:
                    best = (candidate, candidate_slot, candidate_duration)

            if best is None:
                efficiency = (wc.time_efficiency or 100.0) / 100.0
                raw_duration = wo.expected_duration
                adjusted_duration = (
                    raw_duration / efficiency if efficiency > 0 else raw_duration
                )
                slot = None
            else:
                chosen, slot, adjusted_duration = best
                if chosen.id != wc.id:
                    await wo.update(work_center=chosen.id)

            if slot:
                slot_start, slot_end, shift = slot
            else:
                # No slot found within max_days — place it at the earliest legal moment
                # and let the board show the overload.
                slot_start = current_dt
                slot_end = current_dt + timedelta(minutes=adjusted_duration)

            await wo.update(scheduled_start=slot_start, scheduled_end=slot_end)
            finished_at[wo.id] = slot_end
            if slot_end > last_end:
                last_end = slot_end

            # Placed: from here on it occupies its work centre like any other booking.
            pending.discard(wo.id)

        # The order is finished when its LAST operation is — which on a branching
        # routing is not the one placed last.
        await self.update(scheduled_end=last_end)

