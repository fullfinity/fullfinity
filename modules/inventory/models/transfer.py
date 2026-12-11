# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import is_zero
from fullfinity.engine.Q import Q
from fullfinity.engine.savepoint import savepoint

from ._expiry import derive_expiry_dates
from ._procurement import DEDICATED_TRIGGER, DEMAND_DRIVEN_TRIGGERS, RESERVATION_ORDER


class Transfer(Model):
    _verbose_name = "Transfer"
    _collaborate = True
    _track = True
    _follow_fields = ["assigned_to"]
    _order_by = ["scheduled_date DESC", "name DESC"]
    _controlled_edits = [{
        "rows": True,
        "exclusions": ["state"],  # State can still be changed via actions
        "condition": "Q(state__in=['Done', 'Cancelled'])",
    }]

    async def _default_get(cls, context=None):
        """Set default transfer_type based on direction from context."""
        from fullfinity.engine.context import env_ctx

        defaults = await super()._default_get(context)
        if context and context.get("direction"):
            direction = context["direction"]
            env = env_ctx.get()
            company_id = env.default_company_id

            # Find transfer type for this direction in user's company's warehouse.
            # Scoped to that company: TransferType has no company of its own, but it joins
            # to Warehouse which does, so the join is company-filtered. `company_id` is the
            # user's DEFAULT company, which need not be among the companies ticked in the
            # switcher — for those users the join matched nothing and the form simply
            # opened with no transfer type.
            #
            # The company's MAIN warehouse answers first (`Warehouse.main_for_company`): an
            # unordered "first type of this direction in the company" returned whichever
            # warehouse the database happened to read first, so with a second warehouse a
            # new internal transfer opened as "EAST: Internal Transfers". Only a company
            # whose main warehouse has no type of this direction falls through to its other
            # warehouses — in warehouse order, never the database's.
            TransferType = get_model("TransferType")
            Warehouse = get_model("Warehouse")
            transfer_type = None
            main_warehouse = await Warehouse.main_for_company(company_id)
            with as_company(company_id):
                candidates = [main_warehouse] if main_warehouse else []
                candidates += [
                    warehouse
                    for warehouse in await Warehouse.filter(company=company_id)
                    .order_by("sequence ASC", "id ASC")
                    .all()
                    if not main_warehouse or warehouse.id != main_warehouse.id
                ]
                for warehouse in candidates:
                    transfer_type = await TransferType.filter(
                        direction=direction, warehouse=warehouse.id
                    ).order_by("sequence ASC", "id ASC").first()
                    if transfer_type:
                        break

            if transfer_type:
                defaults["transfer_type"] = transfer_type.id
        return defaults

    # =========================================================================
    # DERIVED FROM THE TRANSFER TYPE
    # =========================================================================
    # A transfer's type says where it happens: its warehouse and the locations goods leave
    # from and arrive at. That is the TRANSFER's rule, so it holds on every path — the form,
    # the API, an import, code raising a transfer. It used to live in the form's type effect
    # with a partial copy in `create` (locations only): a transfer created anywhere else and
    # given no warehouse was refused outright. Each value is the caller's once given
    # (editable computes), and only a change of type derives it again. A type that does not
    # name one (a global type has no warehouse) leaves what the transfer holds.

    @Model.calculate("transfer_type")
    async def compute_from_transfer_type(self):
        await self.fetch_related(
            "transfer_type",
            "transfer_type__warehouse",
            "transfer_type__default_source_location",
            "transfer_type__default_dest_location",
        )
        for transfer in self:
            tt = transfer.transfer_type
            if not tt:
                transfer.warehouse = transfer.warehouse
                transfer.source_location = transfer.source_location
                transfer.dest_location = transfer.dest_location
                continue
            transfer.warehouse = tt.warehouse or transfer.warehouse
            transfer.source_location = tt.default_source_location or transfer.source_location
            transfer.dest_location = tt.default_dest_location or transfer.dest_location

    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        calculate="compute_name",
        store=True,
    )
    transfer_type = ManyToOne(
        "TransferType",
        related_name="transfers",
        required=True,
        description="Transfer Type",
        on_delete="RESTRICT",
    )
    # Provenance — how this transfer came to exist. `clone=False` throughout for the reason
    # the whole cluster below carries it: a DUPLICATE is a new demand a user typed, not
    # another leg of the flow that raised the original. Copied over, the new draft would
    # claim to be part of a route chain / batch that never asked for it, and every screen
    # resolving deliveries by these links would show it beside the real one.
    route = ManyToOne(
        "Route",
        related_name="transfers",
        description="Route",
        on_delete="SET NULL",
        hint="Route used to create chained transfers.",
        clone=False,
    )
    route_step = ManyToOne(
        "RouteStep",
        related_name="transfers",
        description="Route Step",
        on_delete="SET NULL",
        hint="Route step that generated this transfer.",
        clone=False,
    )
    transfer_group = ManyToOne(
        "TransferGroup",
        related_name="transfers",
        description="Transfer Group",
        on_delete="SET NULL",
        hint="Grouping for demand merging and scheduling.",
        clone=False,
    )
    scrap_count = Integer(
        default=0,
        description="Scraps",
        aggregate=Count("scrap_orders"),
        store=False,
    )
    can_scrap = Boolean(
        default=False,
        description="Can Scrap",
        calculate="compute_can_scrap",
        store=False,
    )
    state = Selection(
        choices=["Draft", "Waiting", "Ready", "In Progress", "Done", "Cancelled"],
        default="Draft",
        max_length=20,
        description="Status",
        # A copy starts in Draft. Without this the duplicate of a Done delivery is itself
        # Done — a transfer that says goods moved, with no lines saying which.
        clone=False,
    )
    priority = Integer(
        default=0,
        description="Priority",
        hint="Higher numbers indicate higher priority during reservations.",
    )
    is_fully_reserved = Boolean(
        default=False,
        description="Fully Reserved",
        hint="True when every demand line is fully reserved. Maintained by _check_availability; "
        "used to hide the Reserve button once there is no remaining shortfall.",
        # Execution state of the ORIGINAL's reservations. The copy has no lines and holds no
        # stock, so carrying it over would hide the Reserve button on a transfer that has
        # reserved nothing.
        clone=False,
    )
    reservation_notice = Text(
        description="Reservation Notice",
        calculate="compute_reservation_notice",
        store=False,
        hint="Warning shown as an Alert on the Reservations tab when a shortfall remains that "
        "the user must act on (nothing reserved vs. partially reserved). Empty otherwise — a "
        "shortfall that resolves on its own goes to incoming_stock_notice instead.",
    )
    incoming_stock_notice = Text(
        description="Incoming Stock Notice",
        calculate="compute_incoming_stock_notice",
        store=False,
        hint="Informational Alert on the Reservations tab for demand that needs no action "
        "because stock is already on its way — a chain leg awaiting its preceding transfer, "
        "or an on-order quantity being procured. Empty otherwise.",
    )
    # Whether anything is actually HELD for this transfer — what gates Unreserve.
    #
    # Not askable from the view: a Form's `visible` rule is resolved against the record's
    # fetched values, and `lines__reservation` reaches through a to-many into a field the
    # lines grid does not bind, so it never resolved and the button simply never appeared.
    # Counting rows (`lines__isnotnull`) is what it used to ask, and that stopped meaning
    # "something is held" the moment every unit got a row — it offered to release goods that
    # were never held, and clicking it deleted the transfer's only operation rows.
    #
    # A `Count` aggregate, so the database answers it in the same read as the rest of the
    # form: the filter touches only the child's own FK column, which is what an aggregate
    # filter is allowed to see.
    reserved_line_count = Integer(
        default=0,
        aggregate=Count("lines", filter=Q(reservation__isnotnull=True)),
        store=False,
        description="Reserved Lines",
        hint="How many of this transfer's operation lines hold a reservation.",
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="transfers",
        required=True,
        description="Warehouse",
        on_delete="RESTRICT",
        calculate="compute_from_transfer_type",
        store=True,
        readonly=False,
    )
    # Company scoping - derived from warehouse
    company = ManyToOne(
        "Company",
        related_name="transfers",
        description="Company",
        related_field="warehouse__company",
        on_delete="CASCADE",
    )
    source_location = ManyToOne(
        "Location",
        related_name="transfers_from",
        description="Source Location",
        on_delete="RESTRICT",
        filter="Q(location_type__neq='Group')",
        calculate="compute_from_transfer_type",
        store=True,
        readonly=False,
    )
    dest_location = ManyToOne(
        "Location",
        related_name="transfers_to",
        description="Destination Location",
        on_delete="RESTRICT",
        filter="Q(location_type__neq='Group')",
        calculate="compute_from_transfer_type",
        store=True,
        readonly=False,
    )
    contact = ManyToOne(
        "Contact",
        related_name="transfers",
        description="Contact",
        on_delete="SET NULL",
        hint="Supplier for receipts, Customer for deliveries",
        searchable=True,
    )
    scheduled_date = Datetime(description="Scheduled Date")
    effective_date = Datetime(
        description="Effective Date",
        hint="When the goods actually moved. Leave blank to use the moment the transfer is "
        "validated; set it to record paperwork entered late in the period it belongs to. "
        "Stock is valued, and its journal entries dated, on this date.",
        # Set at validation when left blank. A copy has completed nothing.
        clone=False,
    )
    assigned_to = ManyToOne(
        "User",
        related_name="assigned_transfers",
        description="Assigned To",
        on_delete="SET NULL",
        hint="User responsible for picking this transfer. Automatically added as a follower.",
    )

    # Chain fields for multi-step transfers
    origin_transfer = ManyToOne(
        "Transfer",
        related_name="next_transfers",
        description="Previous Transfer",
        on_delete="SET NULL",
        hint="The transfer that precedes this one in a multi-step flow",
        clone=False,
    )
    chain_state = Selection(
        choices=["Pending", "Ready", "Done"],
        max_length=20,
        description="Chain State",
        hint="Pending: waiting for previous transfer.\nReady: can be processed.",
        clone=False,
    )

    # Return fields. A copy is a plain transfer of the same goods, not a second return of
    # the same shipment — keeping `is_return` while dropping the transfer it returns would
    # leave a return that returns nothing.
    is_return = Boolean(default=False, description="Is Return", clone=False)
    return_transfer = ManyToOne(
        "Transfer",
        related_name="return_transfers",
        description="Return Of",
        on_delete="SET NULL",
        hint="The original transfer this return is for",
        clone=False,
    )

    # Backorder fields
    backorder_of = ManyToOne(
        "Transfer",
        related_name="backorders",
        description="Back Order Of",
        on_delete="SET NULL",
        clone=False,
    )

    # Origin document reference
    origin = Char(max_length=255, description="Source", clone=False, index=True, searchable=True)

    # Procurement trace - records why this transfer was auto-created
    # Keys: source ("route_chain" | "push_trigger" | "pull_trigger" | "supply_procurement"),
    # route_id, route_step_id, trigger_id, source_transfer_id, reason
    procurement_trace = JSON(
        default={},
        description="Procurement Trace",
        hint="Records the route, step, and source that created this transfer.",
        clone=False,
    )

    # Plans (demand-level, user-editable in Draft)
    #
    # `clone=True`: the demand rows ARE the document — a duplicate without them is an empty
    # draft, which is what Duplicate produced before. They are owned parts (CASCADE, no life
    # outside their transfer), and the links tying a plan to the order that raised it are
    # marked `clone=False` on TransferPlan so the copy stands on its own rather than posing
    # as a second delivery for the same sale/purchase/manufacturing demand.
    plans = OneToMany(
        related_model="TransferPlan",
        related_name="transfer",
        description="Transfer Plans",
        clone=True,
    )

    # Lines (operation-level, created on confirm via explosion)
    #
    # Deliberately NOT cloned. A line is a reservation against real stock, written by the
    # explosion at confirm; copying one would claim quantities the copy never reserved. The
    # duplicate confirms from its plans and explodes its own.
    lines = OneToMany(
        related_model="TransferLine",
        related_name="transfer",
        description="Transfer Lines",
    )

    # Computed fields
    move_count = Integer(
        default=0,
        calculate="compute_move_count",
        store=False,
        description="Move Count",
    )
    backorder_count = Integer(
        default=0,
        calculate="compute_backorder_count",
        store=False,
        description="Backorders",
        hint="Follow-up transfers raised for the quantity this one could not complete.",
    )
    chain_count = Integer(
        default=0,
        calculate="compute_chain_count",
        store=False,
        description="Chained Transfers",
        hint="The other legs of this multi-step flow — the picks and packs feeding this "
        "shipment, or the shipment the pick feeds.",
    )

    # `id` declared: the number IS the id. It worked without only because another compute on
    # Transfer keeps the engine from computing before the INSERT — an accident, not a guarantee.
    @Model.calculate("id", "transfer_type")
    async def compute_name(self):
        """Generate sequence-based name."""
        for record in self:
            if not record.id:
                record.name = "New"
                continue
            if record.transfer_type:
                record.name = f"{record.transfer_type.code}-{str(record.id).zfill(5)}"
            else:
                record.name = f"TR-{str(record.id).zfill(5)}"

    async def compute_move_count(self):
        """Count related transfer moves."""
        TransferMove = get_model("TransferMove")
        for record in self:
            record.move_count = await TransferMove.filter(transfer=record).count()

    async def compute_backorder_count(self):
        """Count the follow-up transfers raised off this one."""
        Transfer = get_model("Transfer")
        for record in self:
            if not record.id:
                record.backorder_count = 0
                continue
            record.backorder_count = await Transfer.filter(backorder_of=record.id).count()

    async def load_flow_graph(cls, seed_ids):
        """Every transfer reachable from `seed_ids` through the chain's two links.

        A flow is held together by exactly two foreign keys — ``backorder_of`` (a leg
        split across remainders) and ``origin_transfer`` (a leg feeding the next hop) —
        so the set of transfers belonging to the same flow as a seed is that seed's
        connected component when both links are read in either direction.

        Loaded a LEVEL at a time for the WHOLE seed set rather than a flow at a time:
        one query widens the frontier in both directions for every seed at once, so the
        cost is the depth of the deepest flow (three or four hops in practice), not the
        number of records on the page. Walking per seed made a smart-button count issue
        eight queries for ONE order, which a list view then paid per row: adding the
        Deliveries column to an eight-row list took it from 7 queries to 32.

        Returns ``{id: transfer}`` covering every seed's whole flow. Ordering a single
        flow out of it is `_ordered_flow_legs`, which needs no further queries.
        """
        Transfer = get_model("Transfer")

        known = {}
        frontier = [tid for tid in dict.fromkeys(seed_ids) if tid]
        while frontier:
            # One query, both directions: the frontier rows themselves (which carry the
            # FKs pointing UP) and everything pointing AT them (the way DOWN).
            rows = (
                await Transfer.filter(
                    Q(id__in=frontier)
                    | Q(backorder_of__in=frontier)
                    | Q(origin_transfer__in=frontier)
                )
                .skip_calculated_fields()
                .order_by("id ASC")
                .all()
            )
            nxt = []
            for row in rows:
                if row.id not in known:
                    known[row.id] = row
                    nxt.append(row.id)
            # The parents named by rows we now hold, if we have not loaded them yet.
            for row in rows:
                for parent_id in (row.backorder_of_id, row.origin_transfer_id):
                    if parent_id and parent_id not in known:
                        nxt.append(parent_id)
            frontier = list(dict.fromkeys(nxt))

        return known

    def slot_member_ids(cls, leg_id, graph):
        """The transfers occupying one leg's slot, oldest first — read out of `graph`.

        The record form of this is `_slot_family`, which queries; this one answers from an
        already-loaded flow graph so a page can ask it per row for free.
        """
        if leg_id not in graph:
            return []
        children = {}
        for leg in graph.values():
            if leg.backorder_of_id:
                children.setdefault(leg.backorder_of_id, []).append(leg.id)
        for kids in children.values():
            kids.sort()

        root = leg_id
        seen = {leg_id}
        while True:
            parent = graph[root].backorder_of_id if root in graph else None
            if not parent or parent in seen or parent not in graph:
                break
            seen.add(parent)
            root = parent
        family, frontier, member_ids = [root], [root], {root}
        while frontier:
            fresh = [
                kid
                for parent in frontier
                for kid in children.get(parent, ())
                if kid not in member_ids
            ]
            member_ids.update(fresh)
            family.extend(fresh)
            frontier = fresh
        return family

    def _ordered_flow_legs(cls, start_id, graph):
        """One flow's legs in the order they run, read out of an already-loaded `graph`.

        Pure bookkeeping over `load_flow_graph`'s result — no queries. The order is the
        one the walk has always produced: climb to the leg that started the flow, then
        descend hop by hop, each slot in full (the original, then its backorders by id)
        before the legs it feeds.

        Each hop is a SLOT, not a record: validating a leg short leaves its balance in a
        backorder that is still part of this flow. A backorder inherits its original's
        ``origin_transfer``, so a remainder of a MIDDLE leg is already a sibling the walk
        finds — but the first leg has no ``origin_transfer`` to inherit, so its backorder
        would be a detached root and drop out of the flow completely. That is what left a
        short first pick off the order's Deliveries link. Expanding hop by hop through the
        slot keeps every remainder in the flow, wherever it was raised.
        """
        if start_id not in graph:
            return []

        # Backorder children, oldest first — the slot's descent edges.
        children = {}
        for leg in graph.values():
            if leg.backorder_of_id:
                children.setdefault(leg.backorder_of_id, []).append(leg.id)
        for kids in children.values():
            kids.sort()

        def slot_of(leg_id):
            return cls.slot_member_ids(leg_id, graph)

        # Followers by slot member — the chain's descent edges.
        followers = {}
        for leg in graph.values():
            if leg.origin_transfer_id:
                followers.setdefault(leg.origin_transfer_id, []).append(leg.id)
        for legs in followers.values():
            legs.sort()

        # Up to the leg that started the flow. Each hop resolves to the head of its own
        # slot first, so entering the flow through a remainder climbs the same ladder as
        # entering it through the original. Bounded by `seen` so a corrupt cycle can't
        # spin forever.
        root = start_id
        seen = {start_id}
        while True:
            head = slot_of(root)[0]
            seen.add(head)
            parent_id = graph[head].origin_transfer_id if head in graph else None
            if not parent_id or parent_id in seen or parent_id not in graph:
                root = head
                break
            seen.add(parent_id)
            root = parent_id

        ordered = []
        queue = [root]
        while queue:
            leg_id = queue.pop(0)
            if leg_id in ordered:
                continue
            slot = slot_of(leg_id)
            ordered.extend(member for member in slot if member not in ordered)
            for member in slot:
                queue.extend(f for f in followers.get(member, ()) if f not in ordered)

        return ordered


    def flow_carried_values(self):
        """What a NEW leg of this flow inherits from the leg that raised it.

        A multi-step flow is several transfers linked only by `origin_transfer`, and each
        new leg is created in this module — which knows nothing about the documents that
        raise flows. So the values that must travel down a chain are collected here, and a
        module that adds one of its own extends this rather than editing six create() calls
        it does not own:

            def flow_carried_values(self):
                vals = super().flow_carried_values()
                vals["sale_order"] = self.sale_order_id
                return vals

        `origin` is this module's own: the human-readable label naming what raised the flow.
        """
        return {"origin": self.origin}

    def slot_carried_values(self):
        """What another pass at THIS SAME leg inherits — a backorder of it, or a second pass
        raised because it had already gone (`_fork_follower`): the flow's values, and what
        the leg itself IS. A vendor return's last leg is a return; its remainder, shipped
        separately, is still that return. Created as a plain delivery it was refused at
        validation ("Delivery moves should only go to customer or transit locations"),
        and the half of the return left behind could never ship."""
        vals = self.flow_carried_values()
        if self.is_return:
            vals["is_return"] = True
            vals["return_transfer"] = self.return_transfer_id
        return vals

    async def _chain_leg_ids(self):
        """Every leg of this multi-step flow, this record included, in the order they run.

        The single-record form of `load_flow_graph` + `_ordered_flow_legs`. A caller
        holding SEVERAL transfers (or a page of documents that each point at one) should
        load the graph once for all the seeds instead of calling this per record — that is
        what `chain_transfer_ids` does.
        """
        Transfer = get_model("Transfer")
        graph = await Transfer.load_flow_graph([self.id])
        return Transfer._ordered_flow_legs(self.id, graph)

    async def _chain_transfer_ids(self):
        """Every OTHER transfer in this multi-step flow, in order — the chain minus self.

        What the record's own Chain link shows: the legs the user can't already see. The
        rest of this transfer's OWN slot (its backorders, and the original it is a
        remainder of) is excluded — the Backorders link already leads there, and counting
        them here would make a plain single-step transfer with a backorder claim to be a
        multi-step flow.
        """
        own_slot = {member.id for member in await self._slot_family()}
        return [transfer_id for transfer_id in await self._chain_leg_ids() if transfer_id not in own_slot]

    async def chain_transfer_ids(cls, transfer_ids, graph=None):
        """Expand transfer ids to every leg of the flow(s) they belong to, in flow order.

        For callers holding a *document's* leg rather than a transfer record. An order
        links only the one leg that carries its demand — a sale order the final shipment,
        a purchase order the dock receipt — because the internal pick/pack/store legs are
        deliberately created without that demand FK: propagating it would give every
        internal hop a move counting against the order line, so a 4-unit two-step delivery
        would report 8 delivered. The FK stays on the one leg that really delivers, and a
        document's Deliveries/Receipts link expands it here so the user sees the whole
        chain instead of only its last leg.

        Unknown ids are dropped; duplicates across seeds collapse.

        `graph` is an already-loaded `load_flow_graph` result. A caller expanding chains
        for a PAGE of documents loads it once for every seed on the page and passes it
        here per document, so the ordering below stays the single implementation of
        "which legs, in what order" while the queries happen once.
        """
        Transfer = get_model("Transfer")

        # ONE graph load for every seed, however many flows they span, then pure
        # bookkeeping per seed. A seed already covered by a previous seed's chain is
        # skipped before it orders: several lines of one order commonly point at the same
        # delivery, and each was expanding the identical chain again.
        if graph is None:
            graph = await Transfer.load_flow_graph(transfer_ids)
        ordered = []
        for transfer_id in transfer_ids:
            if transfer_id in ordered or transfer_id not in graph:
                continue
            for leg_id in Transfer._ordered_flow_legs(transfer_id, graph):
                if leg_id not in ordered:
                    ordered.append(leg_id)
        return ordered

    async def finished_states(cls):
        """States in which a transfer has stopped representing stock yet to move.

        Everything else is pending. Saying what is FINISHED rather than listing the
        pending states is what makes this extensible: a module that adds a state of its
        own — a hold, an inspection step — is pending automatically instead of silently
        dropping out of every incoming/outgoing figure, and a module that genuinely needs
        different behaviour overrides this method through `__inherit__`.
        """
        return ["Done", "Cancelled"]

    async def pending_for_variants(cls, variant_ids, move_types):
        """Ids of the still-to-happen transfers of `move_types` touching `variant_ids`.

        Demand lives on the TransferPlan and only becomes a TransferLine once it can be
        reserved — an outbound transfer with nothing on hand stays pending carrying a
        plan and no line at all (see `_explode_plans`). So both are consulted: reading
        lines alone silently drops exactly the transfers a user most wants to find.
        """
        if not variant_ids:
            return []

        TransferLine = get_model("TransferLine")
        TransferPlan = get_model("TransferPlan")
        finished = await cls.finished_states()

        ids = set()
        for model in (TransferPlan, TransferLine):
            ids.update(
                await model.filter(
                    product_variant__in=list(variant_ids),
                    transfer__state__nin=finished,
                    transfer__transfer_type__move_type__in=list(move_types),
                )
                .values_list("transfer", flat=True)
                .all()
            )
        ids.discard(None)
        return sorted(ids)

    async def compute_chain_count(self):
        """Count the other legs of this transfer's multi-step flow.

        ONE flow-graph load for the whole page: a list of transfers showing this column
        walked the chain per row, and each walk was a query per hop.
        """
        Transfer = get_model("Transfer")
        ids = [record.id for record in self if record.id]
        graph = await Transfer.load_flow_graph(ids) if ids else {}
        for record in self:
            if not record.id:
                record.chain_count = 0
                continue
            own_slot = set(Transfer.slot_member_ids(record.id, graph))
            record.chain_count = len(
                [leg for leg in Transfer._ordered_flow_legs(record.id, graph) if leg not in own_slot]
            )

    async def action_view_chain(self):
        """Open the other legs of this multi-step flow."""
        chain_ids = await self._chain_transfer_ids()
        if not chain_ids:
            raise UserError(t("This transfer is not part of a multi-step flow."))
        if len(chain_ids) == 1:
            return await get_action(model="Transfer", record_id=chain_ids[0])
        return await get_action(
            identifier="transfer_action",
            global_filter=f"Q(id__in={chain_ids})",
        )

    async def action_view_backorders(self):
        """Open the transfer(s) carrying this one's undelivered balance."""
        Transfer = get_model("Transfer")
        backorder_ids = [t.id for t in await Transfer.filter(backorder_of=self.id).all()]
        if not backorder_ids:
            raise UserError(t("This transfer has no backorder."))
        if len(backorder_ids) == 1:
            return await get_action(model="Transfer", record_id=backorder_ids[0])
        return await get_action(
            identifier="transfer_action",
            global_filter=f"Q(id__in={backorder_ids})",
        )

    async def action_view_backorder_of(self):
        """Open the transfer this one is the backorder of."""
        if not self.backorder_of_id:
            raise UserError(t("This transfer is not a backorder."))
        return await get_action(model="Transfer", record_id=self.backorder_of_id)

    async def action_view_return_transfer(self):
        """Open the transfer whose goods this return sends back."""
        if not self.return_transfer_id:
            raise UserError(t("This transfer is not a return."))
        return await get_action(model="Transfer", record_id=self.return_transfer_id)

    async def get_merge_target(
        cls,
        transfer_type,
        warehouse,
        source_location,
        dest_location,
        scheduled_date=None,
        contact=None,
        origin_transfer=None,
        transfer_group=None,
        route_step=None,
    ):
        """Find a draft transfer suitable for merging lines."""
        filters = {
            "transfer_type": transfer_type,
            "warehouse": warehouse,
            "source_location": source_location,
            "dest_location": dest_location,
            "state": "Draft",
        }
        if scheduled_date:
            filters["scheduled_date"] = scheduled_date
        if contact:
            filters["contact"] = contact
        if origin_transfer:
            filters["origin_transfer"] = origin_transfer
        if transfer_group:
            filters["transfer_group"] = transfer_group
        if route_step:
            filters["route_step"] = route_step

        return await cls.filter(**filters).first()

    async def create(cls, records):
        # A blank location or warehouse handed in is "no value", not an answer: a transfer
        # cannot move goods from nowhere, and code raising one routinely passes whatever a
        # lookup found. Left out, it is derived from the transfer type
        # (`compute_from_transfer_type`) like one the caller never mentioned.
        for record in records:
            for name in ("warehouse", "source_location", "dest_location"):
                if name in record and not record[name]:
                    record.pop(name)
        result = await super().create(records)

        for transfer in result:
            # Recompute name after ID is assigned
            await transfer.compute_name()
            await transfer.update(name=transfer.name)

        return result

    async def action_confirm(self):
        """Confirm the transfer and attempt to reserve stock.

        On confirm:
        1. Validates we have plans with quantity
        2. Explodes plans into TransferLines (always allows partial for outbound)
        3. Creates chain transfers if multi-step
        4. Sets state based on reservation:
           - Ready: stock is reserved (fully or partially)
           - Waiting: no stock available to reserve
        """
        if self.state != "Draft":
            raise UserError("Only draft transfers can be confirmed.")

        await self.fetch_related("plans")

        has_plans = self.plans and any((plan.quantity) > 0 for plan in self.plans)

        if not has_plans:
            raise UserError("Transfer must have at least one product with quantity greater than 0 before confirming.")

        # A return may not plan to bring back more than its original has left. Not a
        # backorder: that is the balance of a return already checked, confirmed while its
        # parent is still being validated (so the parent still counts at its full plan).
        # What the backorder finally moves is checked at its own validation.
        if not self.backorder_of_id and await self._return_is_capped():
            await self._assert_return_within_original(await self._planned_by_key())

        # Both sides, before any stock is reserved — a missing destination used to slip
        # through here and only surface at Mark Done, with the lines already readonly.
        await self._assert_locations_resolvable()

        # Confirming a transfer cascades across module boundaries: a multi-step route creates
        # a TransferGroup (write is manager-only) and On-Demand products spawn PurchaseOrders /
        # ManufacturingOrders — models the operating user need not have write access to. Trusted
        # operation; elevate the whole cascade (the validation guards above stay ACL-plain).
        with elevate():
            await self._ensure_locations_unfrozen()

            # A backorder is the UNDELIVERED BALANCE of demand that was already announced
            # when its parent was confirmed — the chain was built for it, the supply
            # ordered, the pull triggers fired. Announcing it a second time orders the same
            # units twice: a delivery of 10 that shipped 4 raised a fresh purchase for the
            # remaining 6 on top of the one already covering them, ending with 16 on order
            # against an order for 10 (and, before the chain fix, a duplicate pick/pack for
            # goods already staged). It inherits all of it instead.
            #
            # A return of a done transfer is the same: it retraces that one leg backwards,
            # against demand that was announced (and fulfilled) when the original was
            # confirmed. Taking it as new demand built a fresh warehouse chain around it —
            # returning a two-step shipment raised a new pick from stock and left the
            # return waiting behind it, so the goods coming back could never be received.
            # (A return raised with no transfer to reverse — a vendor return — is a new
            # outbound flow and is announced like one.)
            announces_demand = not self.backorder_of_id and not self.return_transfer_id

            # Chain first, THEN reserve. A multi-step delivery turns this transfer into the
            # final ship leg (its source moves to the end of the chain), so reserving before
            # that would hold stock at the wrong location and hand the shipment goods the
            # picks are supposed to bring it.
            if announces_demand:
                await self._create_chain_transfers()

            # Explode plans into lines with reservations (always allow partial)
            await self._explode_plans()

            if announces_demand:
                # Pull-trigger route steps (demand-driven upstream transfers), then supply
                # procurement for "On Demand" products.
                await self._check_route_triggers("Pull")
                await self._execute_supply_procurement()

            # Set state based on reservation status (Ready or Waiting)
            await self._check_availability()

            await self.save()

    async def _create_chain_transfers(self):
        """Create downstream transfers for multi-step warehouse flows."""
        await self.fetch_related("transfer_type", "warehouse", "lines")
        tt = self.transfer_type
        warehouse = self.warehouse

        if not tt or not warehouse:
            return

        route_type_map = {
            "Inbound": "Reception",
            "Outbound": "Delivery",
            "Internal": "Internal",
        }
        route_type = route_type_map.get(tt.direction)

        if route_type:
            created = await self._create_route_chain(route_type)
            if created:
                return

        await warehouse.fetch_related(
            "location_stock", "location_input", "location_output", "location_quality", "location_packing"
        )

        TransferType = get_model("TransferType")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        # Get internal transfer type
        internal_tt = await TransferType.get_internal_transfer_type(warehouse=warehouse)
        if not internal_tt:
            raise UserError(
                t(
                    "No internal transfer type found for warehouse '{warehouse}'. "
                    "Create one in Inventory → Configuration → Transfer Types.",
                    warehouse=warehouse.name,
                )
            )

        # Determine chain based on direction
        if tt.direction == "Inbound":
            chain = self._get_reception_chain(warehouse)
        elif tt.direction == "Outbound":
            chain = self._get_delivery_chain(warehouse)
        else:
            return  # Internal transfers don't create chains

        if len(chain) <= 1:
            return  # No chain needed for direct transfers

        # A delivery runs pick → pack → SHIP: the customer-facing transfer is the last
        # leg, not the first. Built forward it shipped Stock straight to the customer.
        if tt.direction == "Outbound":
            await self._create_upstream_delivery_legs(chain, internal_tt)
            return

        # A multi-step reception RECEIVES at the dock: the goods land at the head of the
        # chain (Input), and the legs below walk them inward. The transfer type's default
        # destination is the warehouse's stock location — right for a direct receipt, but
        # here it put the goods on the shelf on arrival, leaving the QC and put-away legs
        # moving stock that was never at Input.
        await self._retarget_to_chain_head(chain[0])

        # Create downstream transfers from plans (demand level)
        previous_transfer = self
        await self.fetch_related("plans")

        for src_loc, dest_loc in zip(chain[:-1], chain[1:]):
            # Create next transfer in chain
            next_transfer = await Transfer.create(
                transfer_type=internal_tt,
                warehouse=warehouse,
                source_location=src_loc,
                dest_location=dest_loc,
                origin_transfer=previous_transfer,
                chain_state="Pending",
                scheduled_date=self.scheduled_date,
                contact=self.contact,
                **self.flow_carried_values(),
                procurement_trace={
                    "source": "warehouse_chain",
                    "source_transfer_id": previous_transfer.id,
                    "reason": f"Multi-step {tt.direction.lower()} chain from {warehouse.name}",
                },
            )

            # Copy plans to next transfer (uses full demand, not just reserved qty)
            TransferPlan = get_model("TransferPlan")
            for plan in self.plans or []:
                await plan.fetch_related("product_variant", "uom", "lot", "owner")
                await TransferPlan.create(
                    transfer=next_transfer,
                    product_variant=plan.product_variant,
                    quantity=plan.quantity,
                    uom=plan.uom,
                    lot=plan.lot,
                    owner=plan.owner,
                    # The pack and the ordered description travel the whole chain: a pick,
                    # a pack and a ship leg of a cased order are all worked in cases, and
                    # every one of them is printed for someone who has to handle the goods.
                    description=plan.description,
                    packaging=plan.packaging_id,
                    packaging_qty=await plan.packs_for(plan.quantity),
                )

            # Queued behind the receipt, not unconfirmed: Waiting, never the Draft the
            # field default would leave behind (see _create_upstream_delivery_legs).
            await next_transfer._check_availability()
            await next_transfer.save()

            previous_transfer = next_transfer

    async def _retarget_to_chain_head(self, head_location):
        """Land an inbound multi-step receipt at the head of its chain, not on the shelf.

        Mirror of the shipment's source move below: a plan snapshots the transfer's
        destination when it is created, so both the header and the demand rows have to
        move together — one row left pointing at stock would put those goods away on
        arrival, skipping the QC and put-away legs entirely.
        """
        await self.fetch_related("plans", "dest_location")

        old_dest_id = self.dest_location_id
        if old_dest_id == head_location.id:
            return

        self.dest_location = head_location
        await self.save()

        for plan in self.plans or []:
            if plan.dest_location_id == old_dest_id:
                await plan.update(dest_location=head_location)

    async def _create_upstream_delivery_legs(self, chain, internal_tt):
        """Put the pick/pack legs BEFORE this shipment instead of after it.

        A two/three-step delivery is pick → pack → ship, and the shipment — the transfer
        the sale order points at — is the LAST leg. Built the other way round it came out
        as a *direct* delivery (Stock straight to the customer) that was Ready on
        confirmation, with the picks trailing behind as followers: one click marked the
        whole order shipped before anything had been picked, the order's delivered
        quantity moved with it, and the pick legs were left trying to move stock that had
        already left the building.

        So the internal hops are created here as this transfer's PREDECESSORS, and this
        record becomes the ship leg — sourcing from the end of the chain and Pending until
        the picks reach it. Promotion is the existing chain machinery: validating each leg
        walks `next_transfers`, syncs the quantity actually moved and re-reserves the next
        one (see `_update_chain_transfers`).
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        await self.fetch_related("plans", "warehouse", "contact")

        # Each plan snapshots the transfer's source when it is created (so the demand grid
        # shows a real location instead of a blank inherited cell), so they still say
        # "take from stock" and have to move with the header below.
        old_source_id = self.source_location_id

        previous = None
        for src_loc, dest_loc in zip(chain[:-1], chain[1:]):
            leg = await Transfer.create(
                transfer_type=internal_tt,
                warehouse=self.warehouse,
                source_location=src_loc,
                dest_location=dest_loc,
                origin_transfer=previous,
                # Only the first leg can start immediately; the rest wait their turn.
                chain_state="Pending" if previous else None,
                scheduled_date=self.scheduled_date,
                contact=self.contact,
                **self.flow_carried_values(),
                procurement_trace={
                    "source": "warehouse_chain",
                    "shipment_transfer_id": self.id,
                    "reason": f"Multi-step delivery leg feeding {self.name}",
                },
            )

            for plan in self.plans or []:
                await plan.fetch_related("product_variant", "uom", "lot", "owner")
                await TransferPlan.create(
                    transfer=leg,
                    product_variant=plan.product_variant,
                    quantity=plan.quantity,
                    uom=plan.uom,
                    lot=plan.lot,
                    owner=plan.owner,
                    description=plan.description,
                    packaging=plan.packaging_id,
                    packaging_qty=await plan.packs_for(plan.quantity),
                )

            if previous is None:
                # The only leg that can be worked on now: reserve and set its state, the
                # same two calls _update_chain_transfers makes when promoting a follower.
                await leg._explode_plans()

            # Every leg gets its state computed, head or not. A follower has nothing to
            # reserve yet (_check_availability short-circuits on chain_state == "Pending"
            # and reports Waiting), but it is NOT Draft: it is a confirmed part of this
            # order's chain, queued behind the leg in front of it. Left at the field
            # default it showed up in the list as "Draft" beside a Waiting shipment,
            # offering a Confirm button for work already confirmed.
            await leg._check_availability()
            await leg.save()

            previous = leg

        # This transfer is the shipment: it leaves from the end of the chain, once the
        # goods have been brought there.
        self.source_location = chain[-1]
        self.origin_transfer = previous
        self.chain_state = "Pending"
        await self.save()

        # Carry the demand rows across with it — one left pointing at stock would reserve
        # the goods there and ship them straight out, which is the whole bug. A row the
        # user aimed somewhere else on purpose is left as it is.
        for plan in self.plans or []:
            if plan.source_location_id == old_source_id:
                await plan.update(source_location=chain[-1])

    async def _create_route_chain(self, route_type):
        """Create chained transfers based on route steps.

        Tracks created transfers and cleans up orphaned transfers
        if an error occurs mid-chain creation.
        """
        Route = get_model("Route")
        TransferGroup = get_model("TransferGroup")

        await self.fetch_related("plans", "warehouse", "contact", "transfer_type")

        if not self.plans:
            return False

        await self.warehouse.fetch_related("company")
        created = False
        created_transfers = []  # Track for cleanup on failure

        try:
            for plan in self.plans or []:
                await plan.fetch_related("product_variant", "lot", "uom", "owner")
                if not plan.product_variant:
                    continue

                await plan.product_variant.fetch_related("product")
                product = plan.product_variant.product

                await plan.fetch_related("route")
                route = await Route.resolve_route(
                    route_type=route_type,
                    warehouse=self.warehouse,
                    product=product,
                    contact=self.contact,
                    line_route=plan.route,
                )
                if not route:
                    continue

                steps = await route.get_applicable_steps(
                    product=product,
                    contact=self.contact,
                    quantity=plan.quantity,
                )
                if not steps:
                    continue

                matched_index = await self._find_matching_route_step(steps)
                if matched_index is None:
                    continue

                previous_transfer = self
                for step in steps[matched_index + 1 :]:
                    await step.fetch_related("source_location", "dest_location")
                    if not step.source_location or not step.dest_location:
                        raise UserError(
                            t(
                                "Route step '{step}' is missing source or destination location. "
                                "Check route configuration in Inventory → Configuration → Routes.",
                                step=step.name,
                            )
                        )
                    group = await TransferGroup.get_or_create_group(
                        route=route,
                        route_step=step,
                        warehouse=self.warehouse,
                        source_location=step.source_location,
                        dest_location=step.dest_location,
                        scheduled_date=self.scheduled_date,
                        contact=self.contact,
                        origin_reference=self.name,
                        company=self.warehouse.company,
                    )

                    transfer = await step.create_transfer(
                        origin_transfer=previous_transfer,
                        lines_data=[
                            {
                                "product_variant": plan.product_variant,
                                "planned_qty": plan.quantity,
                                "uom": plan.uom,
                                "lot": plan.lot,
                                "owner": plan.owner,
                            }
                        ],
                        transfer_group=group,
                        scheduled_date=self.scheduled_date,
                        merge=True,
                    )

                    created_transfers.append(transfer)
                    previous_transfer = transfer
                    created = True

        except Exception:
            # Clean up any orphaned chain transfers on failure
            for orphan in created_transfers:
                try:
                    await orphan.delete()
                except Exception:
                    pass  # Best effort cleanup
            raise

        return created

    async def _find_matching_route_step(self, steps):
        """Find the route step that matches the current transfer."""
        await self.fetch_related("transfer_type", "source_location", "dest_location")

        for idx, step in enumerate(steps):
            await step.fetch_related("source_location", "dest_location", "transfer_type")
            if step.transfer_type and self.transfer_type and step.transfer_type.id != self.transfer_type.id:
                continue
            if step.source_location and self.source_location and step.source_location.id != self.source_location.id:
                continue
            if step.dest_location and self.dest_location and step.dest_location.id != self.dest_location.id:
                continue
            return idx

        return None

    def _get_reception_chain(self, warehouse):
        """Get location chain for reception based on warehouse steps."""
        if warehouse.reception_steps == "Direct":
            chain = [warehouse.location_stock]
        elif warehouse.reception_steps == "Two-Step":
            chain = [warehouse.location_input, warehouse.location_stock]
        else:  # Three-Step
            chain = [warehouse.location_input, warehouse.location_quality, warehouse.location_stock]

        if any(loc is None for loc in chain):
            raise UserError(
                t(
                    "Warehouse '{warehouse}' is configured for {reception_steps} reception "
                    "but is missing required locations. Reconfigure the warehouse or create the missing locations.",
                    warehouse=warehouse.name,
                    reception_steps=warehouse.reception_steps,
                )
            )
        return chain

    def _get_delivery_chain(self, warehouse):
        """Get location chain for delivery based on warehouse steps."""
        if warehouse.delivery_steps == "Direct":
            chain = [warehouse.location_stock]
        elif warehouse.delivery_steps == "Two-Step":
            chain = [warehouse.location_stock, warehouse.location_output]
        else:  # Three-Step
            chain = [warehouse.location_stock, warehouse.location_packing, warehouse.location_output]

        if any(loc is None for loc in chain):
            raise UserError(
                t(
                    "Warehouse '{warehouse}' is configured for {delivery_steps} delivery "
                    "but is missing required locations. Reconfigure the warehouse or create the missing locations.",
                    warehouse=warehouse.name,
                    delivery_steps=warehouse.delivery_steps,
                )
            )
        return chain

    async def _return_draws_on_stock(self):
        """Whether this return ships goods OUT of the company's stock (a vendor return) —
        and so must reserve them, or a delivery confirmed after it could promise the very
        units it is sending back, and the return could then never ship. A return coming in
        from a customer draws on nothing."""
        if not self.is_return:
            return False
        await self.fetch_related("transfer_type", "source_location")
        if self.transfer_type and self.transfer_type.move_type == "Receipt":
            return False
        source = self.source_location
        return bool(source) and source.location_type in ("Storage", "Group", "Transit")

    async def _explode_plans(self):
        """
        Explode transfer plans into transfer lines with reservations.

        Called during confirmation. For outbound transfers, this creates
        TransferLines linked to StockReservations. For receipts, creates
        simple lines without reservations.

        Always allows partial reservation - if no stock is available,
        the transfer goes to Waiting state instead of failing.
        """
        await self.fetch_related("transfer_type", "plans")

        # A return coming IN (from a customer location) has no stock to reserve. One going OUT
        # of the company's stock — goods sent back to their vendor — draws on the shelf like
        # any delivery, and reserves what it sends (`_return_draws_on_stock`).
        reservation_policy = (
            "None" if self.is_return and not await self._return_draws_on_stock()
            else (self.transfer_type.reservation_policy or "Strict")
        )
        shortfalls = []
        all_lines = []
        pending = []
        reserved_plans = []

        for plan in self.plans or []:
            if plan.quantity <= 0:
                continue

            # Dedicated demand ("To Order") is never served from the shelf: its supply is
            # raised for it alone. Reserving here would hold stock the order will not use
            # AND leave the full quantity to be procured — the same goods twice. So the
            # plan takes the no-reservation path regardless of the type's policy, and
            # `_execute_supply_procurement` procures its whole demand un-netted.
            plan_policy = reservation_policy
            if plan_policy != "None" and await self._plan_is_dedicated(plan):
                plan_policy = "None"

            if plan_policy == "None":
                pending.extend(await self._unreserved_line_vals(plan))
            elif self.ctx.get("skip_reservation"):
                # skip_reservation context: create lines without reservations → lands in Waiting
                await plan.fetch_related("product_variant", "uom", "lot", "owner", "source_location", "dest_location")
                pending.append(dict(
                    transfer=self,
                    transfer_plan=plan,
                    product_variant=plan.product_variant,
                    planned_qty=plan.quantity,
                    uom=plan.uom,
                    lot=plan.lot,
                    owner=plan.owner,
                    description=plan.description,
                    packaging=plan.packaging_id,
                    packaging_qty=await plan.packs_for(await plan.get_qty_in_product_uom(plan.quantity)),
                    source_location=plan.source_location or self.source_location,
                    dest_location=plan.dest_location or self.dest_location,
                ))
            else:
                # Always reserve what IS available, whatever the policy: holding the stock
                # we can get is never wrong, and a Strict type must not fail confirmation
                # just because the warehouse is short — it lands in Waiting instead, and
                # _assert_reservation_policy_satisfied is what refuses to complete it.
                # Reserved now, plan by plan; the lines are written below, all at once.
                pending.extend(await plan._explode_vals(allow_partial=True))
                reserved_plans.append(plan)

        # Every plan's lines in ONE create — one write and one allocation recompute for the
        # transfer, where a create per line recomputed its plan's allocation each time.
        if pending:
            all_lines.extend(await get_model("TransferLine").create(pending))

        # Shortfall, for information. It reads the lines just created, so it follows them —
        # computed for every reserved plan in one query.
        if reserved_plans:
            await get_model("TransferPlan").compute_line_totals(RecordList(reserved_plans))
            for plan in reserved_plans:
                if plan.unreserved_quantity > 0:
                    await plan.fetch_related("product_variant")
                    shortfalls.append(
                        {
                            "product": plan.product_variant.name,
                            "requested": plan.quantity,
                            "available": plan.quantity - plan.unreserved_quantity,
                            "shortfall": plan.unreserved_quantity,
                        }
                    )

        # Store shortfalls info for UI display
        if shortfalls:
            self._shortfalls = shortfalls

    async def _outstanding_plan_names(self):
        """The products this transfer is still waiting on, as one capped phrase.

        The banner used to say only "the outstanding quantity", which on a three-component
        bill is a sentence the reader cannot act on: two of the three were reserved and
        nothing said which one was not. Naming them costs nothing here — a banner is not a
        toast, it stays on the page — and `summarize_list` keeps the length the same on a
        three-line picking and a three-hundred-line one.

        Returns ``(phrase, count)``; the count drives plural agreement in the sentence.
        """
        await self.fetch_related("plans")
        if self.plans:
            await RecordList(self.plans).hydrate_calculated_fields(
                only_fields={"exploded_quantity", "shortfall", "reserved_quantity", "unreserved_quantity", "done_qty"}
            )
            await RecordList(self.plans).fetch_related("uom", "product_variant")
        names = []
        for plan in self.plans or []:
            rounding = plan.uom.rounding if plan.uom else None
            if (plan.quantity) <= 0 or is_zero(plan.unreserved_quantity, rounding=rounding):
                continue
            if plan.product_variant:
                await plan.product_variant.get_display_name()
                names.append(plan.product_variant.display_name)
        unique = list(dict.fromkeys(names))
        return summarize_list(unique, limit=3), len(unique)

    async def _reservation_message(self):
        """The Reservations-tab banner for this transfer, as ``(kind, message)``.

        ``kind`` is ``"warning"`` — a real shortfall the user must act on;
        ``"info"`` — nothing to reserve *yet*, but the stock is already on its way,
        so no action is warranted; or ``None`` — nothing to say (alerts hidden).

        The split exists because the Alert widget's title/colour/icon are static
        view properties, so the two kinds need two self-hiding fields: an
        informational message must not surface under an orange "Insufficient
        stock" warning. See `reservation_notice` / `incoming_stock_notice`.

        Derives the shortfall LIVE from plan/line data (not the stored
        is_fully_reserved flag) so the alert can never lag a stale flag — e.g. a
        fully-reserved picking whose flag predates the field never falsely warns.
        """
        if self.state in ("Draft", "Done", "Cancelled"):
            return None, ""

        # A pending chain leg has nothing to reserve *yet*: its source stock only exists
        # once the preceding leg is validated and drops the goods at this leg's source
        # location (`_update_chain_transfers` then re-explodes the demand and reserves on
        # its own). Both `_reservation_status` and `_check_availability` short-circuit on
        # chain_state == "Pending" — reporting satisfied and hiding the Reserve button —
        # so without this branch a Waiting chain leg's tab renders completely blank and
        # never says why it is waiting. Checked ahead of the shortfall test for that reason.
        if self.chain_state == "Pending":
            await self.fetch_related("origin_transfer", "source_location")
            location = self.source_location
            if self.origin_transfer:
                return "info", t(
                    "Waiting for the preceding transfer {transfer} to be completed. Stock will "
                    "be reserved automatically once the goods arrive at {location}.",
                    transfer=self.origin_transfer.name,
                    location=(location.complete_name or location.name) if location else t("the source location"),
                )
            return "info", t(
                "Waiting for the preceding transfer in this multi-step flow to be completed. "
                "Stock will be reserved automatically once the goods arrive."
            )

        satisfied, any_reserved, _total_demand = await self._reservation_status()
        if satisfied:
            return None, ""

        # Outstanding demand that is on order and resolves to a real supply step will
        # arrive and reserve on its own, so reassure rather than nudge manual reservation
        # — the wrong action for a make-to-order line. See `_shortfall_is_procured`.
        if await self._shortfall_is_procured():
            waiting, count = await self._outstanding_plan_names()
            return "info", t_plural(
                "{components} is on order and will be reserved automatically once it "
                "arrives — no action needed.",
                "{components} are on order and will be reserved automatically once they "
                "arrive — no action needed.",
                count=count,
                components=waiting,
            )

        # Whether anything is HELD, not whether any row exists. Rows exist for the whole
        # demand now, held or not, so asking `self.lines` said "partly reserved" over a
        # transfer holding nothing — contradicting the Reserve button's own toast, which
        # had it right. The lines no longer "cover what was available" either: they cover
        # the demand, and each one reports whether stock is behind it.
        waiting, count = await self._outstanding_plan_names()
        if any_reserved:
            # "Only part" has to survive the naming: it is the whole difference from the
            # nothing-held message below, and it is what tells the reader that picking can
            # start on what IS held.
            return "warning", t_plural(
                "Only part of the demand is reserved — {components} is still awaiting "
                "stock. Use Reserve Stock to try again once more is on hand.",
                "Only part of the demand is reserved — {components} are still awaiting "
                "stock. Use Reserve Stock to try again once more is on hand.",
                count=count,
                components=waiting,
            )
        # No plural pair: the wording is the same whether one component is waiting or ten,
        # so there is nothing for a second form to say.
        return "warning", t(
            "No stock is available to reserve for {components}. Use Reserve Stock to try "
            "again once stock is on hand.",
            components=waiting,
        )

    @Model.calculate("state", "lines", "plans", "chain_state", "origin_transfer")
    async def compute_reservation_notice(self):
        """Shortfall warning for the Reservations tab — see `_reservation_message`."""
        for record in self:
            kind, message = await record._reservation_message()
            record.reservation_notice = message if kind == "warning" else ""

    @Model.calculate("state", "lines", "plans", "chain_state", "origin_transfer")
    async def compute_incoming_stock_notice(self):
        """"Stock is on its way" reassurance for the Reservations tab — see `_reservation_message`."""
        for record in self:
            kind, message = await record._reservation_message()
            record.incoming_stock_notice = message if kind == "info" else ""

    async def _pegged_supply_lots(self, plan):
        """Lots delivered by the supply raised FOR this plan — the seam, empty here.

        The twin of `CostLayer._pegged_layer_ids`, and the same reasoning: base inventory
        cannot know which goods were bought or made for which demand, so the modules that
        raise supply answer it. Reservation consults this so a made-to-order pick takes the
        batch that order paid for, instead of whatever the location's removal strategy
        reaches first — which is how a delivery came to ship a two-year-old lot minutes
        after its own goods were received.

        Only tracked goods have anything to steer here: untracked units are
        interchangeable, so the peg has nothing to say about WHICH to pick and costing
        (`_pegged_layer_ids`) carries the whole answer on its own.

        Returns a list of Lot records, in the order they should be drawn on — the batches
        delivered by the supply assigned to this plan (`SupplyAssignment`), in the order
        it was assigned. To Order writes that assignment when it raises the supply, so
        "the goods bought for this order" is read off the one record that says so.
        """
        SupplyAssignment = get_model("SupplyAssignment")
        TransferLine = get_model("TransferLine")
        await plan.fetch_related("product_variant")
        # A preference derived for the reservation in progress, never shown: read whatever
        # supply it names, whichever app owns it.
        with elevate():
            assignments = await SupplyAssignment.filter(demand=plan.id, state__in=["Assigned", "Reserved"]).all()
            lots = await self._lots_received_for(plan, assignments, TransferLine)
        return lots

    async def _lots_received_for(self, plan, assignments, TransferLine):
        lots, seen = [], set()
        for assignment in assignments:
            transfer_ids = await assignment._received_transfer_ids()
            if not transfer_ids:
                continue
            lines = (
                await TransferLine.filter(
                    transfer__in=transfer_ids, transfer__state="Done",
                    product_variant=plan.product_variant.id, lot__isnotnull=True,
                ).prefetch_related("lot").order_by("id ASC").all()
            )
            for line in lines:
                if line.lot and line.lot.id not in seen:
                    seen.add(line.lot.id)
                    lots.append(line.lot)
        return lots

    async def _reserve_dedicated_lines(self, plan, cap=None):
        """Hold the stock a dedicated plan's own supply has just delivered.

        Its lines already exist and already carry the whole demand, so there is nothing to
        create and no shortfall to work from — what is missing is a CLAIM on the goods that
        have now landed. Reserve-then-attach in one write per line, `reservation` and `lot`
        together, so the line's own lot sync sees them in agreement and leaves the claim
        alone (the same shape the loop below uses to fill a line).

        Without a peg from the receipt back to this demand, "the units raised for this
        order" can only be approximated — but this runs immediately after that receipt
        validates, so what it holds is what just arrived. Returns how many lines were filled.

        ``cap`` (product UoM) holds at most that much — the units assigned to this order.
        A line that is only partly covered keeps the covered part, and the rest of the
        demand gets its own waiting row again, so the grid still carries the whole demand.
        """
        StockReservation = get_model("StockReservation")
        TransferLine = get_model("TransferLine")

        await self.fetch_related("lines", "source_location")
        await plan.fetch_related("product_variant", "uom", "owner", "source_location")
        pending = [
            line
            for line in (self.lines or [])
            if line.transfer_plan_id == plan.id and not line.reservation_id and (line.planned_qty) > 0
        ]
        if not pending:
            return 0

        filled = 0
        remaining = cap
        for line in pending:
            if remaining is not None and remaining <= 0:
                break
            await line.fetch_related("product_variant", "uom", "lot", "owner", "source_location")
            location = line.source_location or plan.source_location or self.source_location
            if not location:
                continue
            # In the variant's UoM — the line speaks its own (see the UoM boundary note on
            # TransferPlan).
            wanted = await line.get_qty_in_product_uom(line.planned_qty)
            if remaining is not None:
                wanted = min(wanted, remaining)
            reservations = []
            if not line.lot:
                # Take this order's OWN goods first, batch by batch. Without this the call
                # below applies the location's removal strategy and hands a made-to-order
                # pick the oldest lot on the shelf — the one thing "To Order" promises it
                # will not do.
                for pegged_lot in await self._pegged_supply_lots(plan):
                    if wanted <= 0:
                        break
                    taken = await StockReservation.reserve_stock(
                        product_variant=line.product_variant,
                        location=location,
                        quantity=wanted,
                        lot=pegged_lot,
                        owner=line.owner,
                        origin_model="Transfer",
                        origin_id=self.id,
                        origin_line_model="TransferPlan",
                        origin_line_id=plan.id,
                        origin_reference=self.name,
                        allow_partial=True,
                        priority=self.priority,
                    )
                    reservations.extend(taken)
                    wanted -= sum(r.quantity for r in taken)

            # Whatever the peg could not cover — its goods gone, or none pegged at all —
            # comes from the ordinary pool. A pick that cannot be served by its own supply
            # still ships; which layers paid for it stays recorded on the layers.
            if wanted > 0:
                reservations.extend(
                    await StockReservation.reserve_stock(
                        product_variant=line.product_variant,
                        location=location,
                        quantity=wanted,
                        lot=line.lot,
                        owner=line.owner,
                        origin_model="Transfer",
                        origin_id=self.id,
                        origin_line_model="TransferPlan",
                        origin_line_id=plan.id,
                        origin_reference=self.name,
                        allow_partial=True,
                        priority=self.priority,
                    )
                )
            if not reservations:
                # The supply is not on the shelf yet (a partial receipt, a different
                # warehouse). The line keeps its quantity and stays unreserved, exactly as
                # it was — this is a sweep, not a promise that stock is there.
                continue
            if remaining is not None:
                remaining -= sum(r.quantity for r in reservations)

            first = reservations[0]
            await first.fetch_related("location", "lot")
            await line.update(
                planned_qty=await line.qty_from_product_uom(first.quantity),
                lot=first.lot or line.lot,
                source_location=first.location or location,
                reservation=first,
            )
            filled += 1
            # Stock spread across bins gets a line per bin, as an ordinary reservation does.
            for extra in reservations[1:]:
                await extra.fetch_related("location", "lot")
                await TransferLine.create(
                    transfer=self,
                    transfer_plan=plan,
                    product_variant=line.product_variant,
                    planned_qty=await line.qty_from_product_uom(extra.quantity),
                    uom=line.uom,
                    lot=extra.lot or line.lot,
                    owner=line.owner,
                    description=line.description,
                    packaging=line.packaging_id,
                    packaging_qty=await line.packs_for(extra.quantity),
                    source_location=extra.location,
                    dest_location=line.dest_location_id,
                    reservation=extra,
                )
        if filled:
            # A line holds one reservation and carries its quantity, so a line the stock
            # covered only partly now says less than it did. The rest of the demand still
            # has to move: it gets its waiting row back instead of silently leaving the grid.
            await self.fetch_related("lines")
            await plan.compute_line_totals()
            if plan.shortfall > 0:
                await self._create_unreserved_lines(plan, quantity=plan.shortfall)
                await self.fetch_related("lines")
        return filled

    async def _create_unreserved_lines(self, plan, quantity=None):
        """Operation rows for demand that holds no stock — and their only maker.

        A receipt, a return, a `None`-policy type and a dedicated ("To Order") plan hold
        nothing by their nature; an ordinary delivery holds nothing for the part of its
        demand that stock could not cover. Either way the units still have to move, so they
        still get a row, and the row reports that nothing is behind it.

        Two ways in. With no `quantity` it makes the plan's WHOLE demand, and only if the
        plan has no lines at all — the rebuild after Unreserve, which deletes every line and
        (for a dedicated plan) leaves nothing else able to make them again. With a
        `quantity` it makes exactly that much regardless of what else is there — the
        remainder left over once reservation has taken what it could.

        Returns the lines created.
        """
        vals = await self._unreserved_line_vals(plan, quantity=quantity)
        if not vals:
            return []
        return list(await get_model("TransferLine").create(vals))

    async def _unreserved_line_vals(self, plan, quantity=None):
        """The values of the lines `_create_unreserved_lines` writes, without writing them —
        so confirming a transfer creates every plan's lines in one call."""

        if quantity is None:
            existing = [line for line in (self.lines or []) if line.transfer_plan_id == plan.id]
            if existing:
                return []
            quantity = plan.quantity

        await plan.fetch_related("uom")
        rounding = plan.uom.rounding if plan.uom else None
        if quantity <= 0 or is_zero(quantity, rounding=rounding):
            return []

        await plan.fetch_related("product_variant", "uom", "lot", "owner", "source_location", "dest_location")
        await plan.product_variant.fetch_related("product")
        product = plan.product_variant.product

        # Apply putaway rules for receipts: route to correct storage bin
        raw_dest = plan.dest_location or self.dest_location
        if self.transfer_type.move_type == "Receipt":
            StorageRule = get_model("StorageRule")
            putaway_dest = await StorageRule.find_storage_location(
                trigger_location=raw_dest,
                product=product,
                product_variant=plan.product_variant,
                quantity=quantity,
            )
            effective_dest = putaway_dest or raw_dest
        else:
            effective_dest = raw_dest

        created = []
        # Serial-tracked: one line per unit (each serial = qty 1)
        if product and product.tracking == "Serial":
            qty = int(quantity)
            for _ in range(qty):
                # Propagate lot only when qty=1 (single known serial pre-assigned)
                line_lot = plan.lot if qty == 1 else None
                created.append(
                    dict(
                        transfer=self,
                        transfer_plan=plan,
                        product_variant=plan.product_variant,
                        planned_qty=1,
                        uom=plan.uom,
                        lot=line_lot,
                        owner=plan.owner,
                        description=plan.description,
                        packaging=plan.packaging_id,
                        packaging_qty=await plan.packs_for(1),
                        source_location=plan.source_location or self.source_location,
                        dest_location=effective_dest,
                    )
                )
        else:
            created.append(
                dict(
                    transfer=self,
                    transfer_plan=plan,
                    product_variant=plan.product_variant,
                    planned_qty=quantity,
                    uom=plan.uom,
                    lot=plan.lot,
                    owner=plan.owner,
                    description=plan.description,
                    packaging=plan.packaging_id,
                    packaging_qty=await plan.packs_for(await plan.get_qty_in_product_uom(quantity)),
                    source_location=plan.source_location or self.source_location,
                    dest_location=effective_dest,
                )
            )
        return created

    async def _plan_procurement_trigger(self, plan, product):
        """When to supply this plan — on demand, or from stock.

        The product's own Procurement setting, unless the demand behind the plan overrides
        it. Procurement (WHEN to supply) and route (HOW to supply) are separate axes here,
        so a route override deliberately does NOT imply on-demand: `sale_inventory`
        overrides this hook so a sale line can carry its own Procurement, on the axis it
        belongs to, rather than smuggling timing into the route field.

        A kit answers "To Stock" whatever its column says. The bundle itself is never
        bought or made — it explodes into components, and each of those is supplied on its
        own Procurement — so demand-driven timing on the kit would procure a thing that is
        never supplied. Resolved here rather than pinned onto the product when its Kit BoM
        was created: derived, it follows the BoM in and out of existence.
        """
        return "To Stock" if product.is_kit else product.procurement_trigger

    async def _chain_reserved_qty(self, variant_id):
        """Stock this whole flow already holds for one variant.

        A multi-step delivery is several transfers linked by `origin_transfer`, and only
        the leg that reaches into stock reserves anything. Any question of the form "how
        much of this demand is already covered" therefore has to be asked of the flow,
        not of one leg — asked of the ship leg alone the answer is always zero.
        """
        TransferPlan = get_model("TransferPlan")
        StockReservation = get_model("StockReservation")

        leg_ids = await self._chain_leg_ids()
        plans = await TransferPlan.filter(
            transfer__in=leg_ids, product_variant=variant_id
        ).all()
        if not plans:
            return 0
        return (
            await StockReservation.filter(
                origin_line_model="TransferPlan", origin_line_id__in=[p.id for p in plans]
            ).sum("quantity")
            or 0
        )

    async def _plan_is_dedicated(self, plan):
        """Whether this plan's supply belongs to it alone.

        "To Order" demand is not served from stock on hand: the units delivered are the
        ones raised for it. Both halves of that follow from this one answer — the plan is
        left unreserved when the transfer is exploded, and its whole demand is procured
        rather than netted — so they can never disagree.
        """
        await plan.fetch_related("product_variant")
        if not plan.product_variant:
            return False
        await plan.product_variant.fetch_related("product")
        product = plan.product_variant.product
        if not product:
            return False
        return await self._plan_procurement_trigger(plan, product) == DEDICATED_TRIGGER

    async def _shortfall_is_procured(self):
        """True when this transfer's entire outstanding shortfall is being procured
        automatically (so no manual reservation is warranted).

        The accurate signal — NOT merely `procurement_trigger == "On Demand"`, which
        is only the intent. Each outstanding plan must be an On-Demand product whose
        Supply route resolves to a *procuring* step: one whose action is not a base
        routing no-op (Pull/Push). A procuring action can only exist because a
        supply module registered it (purchase_inventory → Buy, mrp → Manufacture,
        …), which is exactly the module that raised the supply order and reserves
        the delivery when it arrives — so base need not name those actions, only
        exclude its own.

        Returns False if there is no shortfall, or if any outstanding plan is a
        make-to-stock shortage, or an On-Demand product with no resolvable Supply
        route, or one whose route resolves to Pull/Push only (an inert config the
        product validator already rejects, guarded here too).
        """
        non_procuring = {"Pull", "Push"}
        await self.fetch_related("plans")
        any_shortfall = False
        # One query for every plan, not one per plan: `compute_line_totals` derives all three
        # values for a whole recordset in a single aggregate, which is the entire reason it is
        # written that way. Called row-by-row it issued one round trip per line.
        if self.plans:
            await RecordList(self.plans).hydrate_calculated_fields(only_fields={"exploded_quantity", "shortfall", "reserved_quantity", "unreserved_quantity", "done_qty"})
        for plan in self.plans or []:
            if (plan.quantity) <= 0:
                continue
            await plan.fetch_related("uom", "product_variant", "route")
            rounding = plan.uom.rounding if plan.uom else None
            if is_zero(plan.unreserved_quantity, rounding=rounding):
                continue
            any_shortfall = True
            if not plan.product_variant:
                return False
            await plan.product_variant.fetch_related("product")
            product = plan.product_variant.product
            if (
                not product
                or await self._plan_procurement_trigger(plan, product) not in DEMAND_DRIVEN_TRIGGERS
            ):
                return False  # a make-to-stock shortfall — manual reservation applies

            line_route = plan.route
            if line_route and line_route.active and line_route.route_type == "Supply":
                supply_routes = [line_route]
            else:
                await product.fetch_related("routes")
                supply_routes = [r for r in (product.routes or []) if r.route_type == "Supply" and r.active]
            if not supply_routes:
                return False
            chosen = sorted(supply_routes, key=lambda r: (r.sequence, r.id))[0]
            steps = await chosen.get_applicable_steps(product=product)
            if not any((step.action or "") not in non_procuring for step in steps):
                return False  # resolves only to routing no-ops — nothing procures it

        return any_shortfall

    async def _reservation_status(self):
        """Live reservation status from current plan/line data — the single source of
        truth for both the stored ``is_fully_reserved`` flag (see ``_check_availability``)
        and the Reservations-tab alert (see ``compute_reservation_notice``).

        Returns ``(satisfied, any_reserved, total_demand)``:
          - ``satisfied``  — nothing left to reserve. True for the cases that need no
            source stock (receipts, returns, no-reservation policy, chain-pending) and,
            for outbound/internal transfers, once no plan carries a remaining shortfall.
          - ``any_reserved`` — at least one plan has stock exploded into reserved lines;
            drives the Ready/Waiting split when partial reservation is allowed.
          - ``total_demand`` — summed plan demand (>0 guard for the strict Ready split).

        Measured against each plan's shortfall (demand not yet exploded into reserved
        lines) and rounded per the plan's own UoM so float dust never fakes a leftover.
        """
        await self.fetch_related("transfer_type", "plans")

        if (
            (self.is_return and not await self._return_draws_on_stock())
            or self.transfer_type.move_type == "Receipt"
            or self.chain_state == "Pending"
            or (self.transfer_type.reservation_policy or "Strict") == "None"
        ):
            return True, True, 0

        any_reserved = False
        total_demand = 0
        any_shortfall = False
        # One query for every plan, not one per plan: `compute_line_totals` derives all three
        # values for a whole recordset in a single aggregate, which is the entire reason it is
        # written that way. Called row-by-row it issued one round trip per line.
        if self.plans:
            await RecordList(self.plans).hydrate_calculated_fields(only_fields={"exploded_quantity", "shortfall", "reserved_quantity", "unreserved_quantity", "done_qty"})
            await RecordList(self.plans).fetch_related("uom")
        for plan in self.plans or []:
            demand = plan.quantity
            if demand <= 0:
                continue
            total_demand += demand

            rounding = plan.uom.rounding if plan.uom else None

            if not is_zero(plan.unreserved_quantity, rounding=rounding):
                any_shortfall = True
            if not is_zero(plan.reserved_quantity, rounding=rounding):
                any_reserved = True

        satisfied = total_demand <= 0 or not any_shortfall
        return satisfied, any_reserved, total_demand

    async def _assert_reservation_policy_satisfied(self):
        """Refuse to complete a Strict transfer whose demand is not fully reserved.

        "Strict" is a promise that the goods are held, so it has to be enforced at the one
        moment stock actually moves. State alone cannot carry it: recording a pick flips a
        Waiting transfer to In Progress (see ``_mark_started``), and In Progress is a
        validatable state — which is how a strictly-reserved transfer could be marked done
        with half its demand unreserved. Receipts, returns, chain-pending transfers and the
        Partial/None policies all report satisfied from ``_reservation_status``, so they
        never reach the raise.
        """
        if (self.transfer_type.reservation_policy or "Strict") != "Strict":
            return

        satisfied, _any_reserved, _total_demand = await self._reservation_status()
        if satisfied:
            return

        # _reservation_status refreshed every plan's shortfall on the way here.
        shortages = []
        for plan in self.plans or []:
            await plan.fetch_related("product_variant", "uom")
            rounding = plan.uom.rounding if plan.uom else None
            if is_zero(plan.unreserved_quantity, rounding=rounding):
                continue
            shortages.append(
                t(
                    "{product} ({quantity} short)",
                    product=plan.product_variant.name,
                    quantity=f"{plan.unreserved_quantity:g}",
                )
            )

        raise UserError(
            t(
                "Still unreserved: {shortages}. '{transfer_type}' reserves strictly, so "
                "reserve the rest or reduce the demand.",
                transfer_type=self.transfer_type.name,
                shortages=summarize_list(shortages) or t("part of the demand"),
            )
        )

    async def _check_availability(self):
        """Check if transfer is ready to be processed.

        Sets state to:
        - Ready: receipts, no-reservation policy, or has reservations
        - Waiting: outbound with no reservations yet

        When "Allow Partial Reservation" setting is disabled, requires
        all demand to be fully reserved before setting Ready state.
        """
        await self.fetch_related("transfer_type", "lines", "plans")

        # Default: nothing outstanding to reserve (the demand path below overrides this
        # when there is a shortfall). Keeps the Reserve button hidden for receipts,
        # returns, no-reservation policies, and chain-pending transfers.
        self.is_fully_reserved = True

        # A return coming in is always Ready — no source stock needed. One shipping out of
        # stock is held to its reservation like any outbound transfer.
        if self.is_return and not await self._return_draws_on_stock():
            self.state = "Ready"
            return

        # Receipts are always ready (no source stock needed)
        if self.transfer_type.move_type == "Receipt":
            self.state = "Ready"
            return

        # Chain transfers in "Pending" state are waiting
        if self.chain_state == "Pending":
            self.state = "Waiting"
            return

        reservation_policy = self.transfer_type.reservation_policy or "Strict"
        if reservation_policy == "None":
            self.state = "Ready"
            return

        # The transfer type's own policy decides the Ready threshold — there is no second,
        # global switch for it. "Strict" means exactly what its name says: not Ready (and,
        # per action_validate, not completable) until every line is fully reserved.
        allow_partial = reservation_policy == "Partial"

        # Measure reservation status against each plan's *shortfall* — the demand not
        # yet exploded into reserved lines — the exact metric action_reserve_stock uses
        # to decide what to reserve. Comparing live reservation totals against demand
        # instead lets the two disagree: a picking where every plan is fully reserved
        # (reserving again would create no new line) could still show is_fully_reserved
        # =False and keep the Reserve button on screen. _reservation_status() is the one
        # source of truth shared with the Reservations-tab alert.
        satisfied, any_reserved, total_demand = await self._reservation_status()

        # Fully reserved when there is no demand, or no plan has any remaining
        # shortfall — precisely the condition under which the Reserve button should
        # disappear, since reserving again could not create a single new line.
        self.is_fully_reserved = satisfied

        if not allow_partial:
            # Strict: only Ready once every plan is fully reserved
            if self.is_fully_reserved and total_demand > 0:
                self.state = "Ready"
            else:
                self.state = "Waiting"
        else:
            # Partial allowed: Ready as soon as anything is reserved
            if any_reserved:
                self.state = "Ready"
            else:
                self.state = "Waiting"

    async def product_variant_ids(self):
        """The variants this transfer moves — its demand and its operation rows. What a
        scrap raised on it can be of."""
        await self.fetch_related("plans", "lines")
        ids = {plan.product_variant_id for plan in self.plans or []}
        ids.update(line.product_variant_id for line in self.lines or [])
        return {i for i in ids if i}

    async def goods_location(self, variant_id=None):
        """Where this transfer has its goods now, as a location they can be scrapped from —
        or None when they are not in one of our own storage locations (a receipt still with
        the vendor, a delivery already with the customer).

        Until it is done they are where it takes them from; once done, where it put them.
        For one product, the location its rows name when they all name the same one (the
        bin a pick reserves from, the shelf a putaway chose), else the transfer's own.
        """
        await self.fetch_related("source_location", "dest_location")
        done = self.state == "Done"
        location = self.dest_location if done else self.source_location
        if variant_id:
            lines = (
                await get_model("TransferLine")
                .filter(transfer=self.id, product_variant=variant_id)
                .prefetch_related("source_location", "dest_location")
                .all()
            )
            if done:
                lines = [line for line in lines if line.done_qty > 0]
            named = {
                (line.dest_location if done else line.source_location).id: (
                    line.dest_location if done else line.source_location
                )
                for line in lines
                if (line.dest_location_id if done else line.source_location_id)
            }
            if len(named) == 1:
                location = next(iter(named.values()))
        if not location or location.location_type != "Storage":
            return None
        return location

    @Model.calculate("state", "source_location", "dest_location")
    async def compute_can_scrap(self):
        """Whether the Scrap button applies: the goods are being worked on or have arrived,
        and they sit in one of our own storage locations (`goods_location`'s rule)."""
        await self.fetch_related("source_location", "dest_location")
        for transfer in self:
            location = transfer.dest_location if transfer.state == "Done" else transfer.source_location
            transfer.can_scrap = bool(
                transfer.state in ("Ready", "In Progress", "Done")
                and location
                and location.location_type == "Storage"
            )

    async def action_scrap(self):
        """Open a new scrap for goods found damaged on this transfer, unsaved, with the
        transfer filled in — and the product too when it moves only one. The scrap resolves
        where the goods are from the transfer (`ScrapOrder.compute_source_location`), so a
        scrap raised by any other path agrees; leaving the form saves nothing."""
        location = await self.goods_location()
        if self.state not in ("Ready", "In Progress", "Done") or not location:
            raise UserError(
                t(
                    "Nothing on {transfer} is in one of your storage locations to scrap.",
                    transfer=self.name,
                )
            )
        ctx = {"default_transfer": self.id, "default_source_location": location.id}
        variants = await self.product_variant_ids()
        if len(variants) == 1:
            ctx["default_product_variant"] = next(iter(variants))
        return await get_action(
            identifier="scrap_order_action", model="ScrapOrder", record_id="new", ctx=ctx
        )

    async def action_view_scraps(self):
        """The scrap orders raised on this transfer."""
        return await get_action(
            identifier="scrap_order_action",
            global_filter=f"Q(transfer__eq={self.id})",
            ctx={"default_transfer": self.id},
        )

    async def recover_reservation(self):
        """After stock this transfer held was lost (scrapped), reserve replacements from
        what is on hand and re-derive whether it is ready.

        Only while it is Waiting or Ready: once picking has started its state reflects the
        work recorded, and the rows left holding nothing are there for the picker to see.
        """
        if self.state not in ("Waiting", "Ready"):
            return
        await self.reserve_available_stock()
        await self._check_availability()
        await self.save()

    async def _mark_started(self):
        """Auto-transition to In Progress the first time picking work is recorded.

        Called from TransferLine when a line's done_qty becomes > 0 while the
        transfer is still Waiting/Ready. There is no manual "Start" button — the
        state reflects genuine work (a recorded pick), not an extra click. No-op
        in any other state (Draft/In Progress/Done/Cancelled)."""
        if self.state not in ["Waiting", "Ready"]:
            return

        self.state = "In Progress"
        await self.save()

    async def _demand_coverage(self):
        """How much of this transfer's demand is held for it, as ``(total, covered)`` LINES.

        Counted in demand lines rather than quantity because that is what the user is
        looking at — thirty component rows, of which some number are now covered. Measured
        on what is actually HELD, rounded per the plan's own UoM so float dust never leaves
        a line looking short forever. Not on `shortfall`, which asks whether a row exists:
        every unit has a row now, held or not, so that reads "all covered" always.
        """
        total = 0
        covered = 0
        # One query for every plan, not one per plan: `compute_line_totals` derives all three
        # values for a whole recordset in a single aggregate, which is the entire reason it is
        # written that way. Called row-by-row it issued one round trip per line.
        if self.plans:
            await RecordList(self.plans).hydrate_calculated_fields(only_fields={"exploded_quantity", "shortfall", "reserved_quantity", "unreserved_quantity", "done_qty"})
            await RecordList(self.plans).fetch_related("uom")
        for plan in self.plans or []:
            if (plan.quantity) <= 0:
                continue
            total += 1
            rounding = plan.uom.rounding if plan.uom else None
            if is_zero(plan.unreserved_quantity, rounding=rounding):
                covered += 1
        return total, covered

    async def reserve_available_stock(self, supply_arrived=False, caps=None):
        """Reserve whatever is on hand for this transfer's outstanding demand.

        ``caps`` — ``{plan id: quantity in the product's UoM}`` — reserves for THOSE plans
        only, each at most that much: what someone decided this order gets (Assign on the
        Allocation screen, units taken from another order, an assignment whose supply just
        landed). A dedicated ("To Order") plan named in ``caps`` is served too — the decision
        that it gets these units is exactly what its policy waits for.

        ``supply_arrived`` is set by the paths that run when a demand's own supply has just
        landed at the leg it serves (a chain leg promoted by its predecessor). It is what lets a DEDICATED ("To Order") plan be
        reserved at all: the goods it caused to be ordered are on the shelf now, and this
        runs immediately after they land, so what it holds is those units. Left false — the
        Reserve button, the nightly sweep — a dedicated plan is still never served
        speculatively from free stock.

        Does the work and REPORTS, rather than raising: reserving twelve of thirty lines
        is a success — those twelve reservations are real and committed — and "the stock
        has not arrived yet" is the normal state of a transfer that is waiting, not a user
        mistake. Raising for it could only ever describe the all-or-nothing case, which is
        why a partial reservation used to complete in total silence.

        Returns a summary the caller turns into whatever its surface needs::

            {"applicable": bool, "total": int, "covered": int, "short": int,
             "newly_reserved": int, "lot_blocked": [(product, qty), …]}

        ``applicable`` is False when reservation does not apply at all (a receipt, or a
        no-reservation policy). Background sweeps ignore the return entirely; the two
        buttons render it (see `action_reserve_stock`). Genuine misuse — reserving a
        transfer that is not Waiting/Ready — still raises.
        """
        if self.state not in ["Waiting", "Ready"]:
            raise UserError("Can only reserve stock for waiting or ready transfers.")

        await self.fetch_related("transfer_type", "plans", "lines")

        # Skip receipts and no-reservation policies
        if self.transfer_type.move_type == "Receipt":
            return {"applicable": False}
        if self.transfer_type.reservation_policy == "None":
            return {"applicable": False}

        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")

        # Find plans that have shortfall (unreserved quantity)
        newly_reserved = 0
        searched_locations = []
        lot_blocked = []  # (product, qty): tracked stock on hand but with no lot assigned
        # One query for every plan, not one per plan: `compute_line_totals` derives all three
        # values for a whole recordset in a single aggregate, which is the entire reason it is
        # written that way. Called row-by-row it issued one round trip per line.
        if self.plans:
            await RecordList(self.plans).hydrate_calculated_fields(only_fields={"exploded_quantity", "shortfall", "reserved_quantity", "unreserved_quantity", "done_qty"})

        # Dedicated ("To Order") plans are settled BEFORE the shortfall loop, because they
        # never reach it: their lines carry the whole demand — unreserved, since at confirm
        # the goods were still on order — so `shortfall` reads zero and the loop skips them.
        # Which is why nothing ever reserved one, and why an Unreserve that deleted their
        # lines was unrecoverable: both halves are here now.
        dedicated_rebuilt = False
        for plan in self.plans or []:
            if (plan.quantity) <= 0 or not await self._plan_is_dedicated(plan):
                continue
            if caps is not None:
                if plan.id in caps:
                    newly_reserved += await self._reserve_dedicated_lines(plan, cap=caps[plan.id])
                    dedicated_rebuilt = True
            elif supply_arrived:
                newly_reserved += await self._reserve_dedicated_lines(plan)
            elif await self._create_unreserved_lines(plan):
                dedicated_rebuilt = True
        if dedicated_rebuilt:
            # The rebuild changed what the plans have been exploded into, and the loop below
            # (and the coverage summary after it) both read those figures.
            await self.fetch_related("lines")
            await RecordList(self.plans).hydrate_calculated_fields(
                only_fields={"exploded_quantity", "shortfall", "reserved_quantity", "unreserved_quantity", "done_qty"}
            )

        for plan in self.plans or []:
            if plan.unreserved_quantity <= 0:
                continue
            if caps is not None and plan.id not in caps:
                continue

            # Handled by the pass above, on its own terms — a dedicated plan's lines carry
            # the whole demand unreserved, so it never has a shortfall to work from here.
            if await self._plan_is_dedicated(plan):
                continue

            # Try to reserve the shortfall
            await plan.fetch_related(
                "product_variant", "uom", "lot", "owner", "source_location", "dest_location", "transfer"
            )
            await plan.transfer.fetch_related("source_location", "dest_location", "transfer_type")

            source_location = plan.source_location or plan.transfer.source_location
            if not source_location:
                continue

            searched_locations.append(
                (plan.product_variant.name, source_location.complete_name or source_location.name)
            )

            # Try to reserve additional stock. The shortfall is in the PLAN's UoM and
            # reserve_stock measures against stock levels, so convert (see the UoM
            # boundary note on TransferPlan).
            wanted = await plan.get_qty_in_product_uom(plan.unreserved_quantity)
            if caps is not None:
                wanted = min(wanted, caps[plan.id])
                if wanted <= 0:
                    continue
            reservations = await StockReservation.reserve_stock(
                product_variant=plan.product_variant,
                location=source_location,
                quantity=wanted,
                lot=plan.lot,
                owner=plan.owner,
                origin_model="Transfer",
                origin_id=self.id,
                origin_line_model="TransferPlan",
                origin_line_id=plan.id,
                origin_reference=self.name,
                allow_partial=True,
                priority=self.priority,
            )

            # Nothing reserved: if the product is tracked and has un-lotted stock
            # on hand at the source, that's why — capture it for a precise error.
            if not reservations:
                await self._note_lot_blocked_stock(plan, source_location, lot_blocked)

            # This plan's rows that hold nothing and have had nothing picked. They ARE the
            # demand this reservation just satisfied, so they are rebuilt from the answer
            # rather than left beside it — one row was 1 unit awaiting stock, and reserving
            # that unit added a second row instead of filling the first, showing two units
            # for a demand of one.
            #
            # Rebuilt, not filled in place: a reservation may cover only part of what a row
            # was carrying, and a line holds at most one reservation — so 4 of 10 has to
            # become a row of 4 and a row of 6, which no in-place edit of one row expresses.
            # They carry nothing a user chose (a lot picked on one would have reserved it),
            # so replacing them loses nothing.
            waiting = [
                line
                for line in (self.lines or [])
                if line.transfer_plan_id == plan.id
                and not line.reservation_id
                and not (line.done_qty)
            ]

            # Create lines for new reservations
            for reservation in reservations:
                await reservation.fetch_related("stock_level", "lot", "location")
                line_lot = reservation.lot or plan.lot
                line_source_location = reservation.location or source_location

                # Lines speak the plan's UoM; the reservation speaks the variant's.
                line_qty = await plan.qty_from_product_uom(reservation.quantity)

                if waiting:
                    # Fill the row that was already waiting for this stock rather than
                    # adding one beside it. The row is what the user has been looking at,
                    # and a second one would show two units of work for one unit of demand.
                    # Lot and reservation land in the same write, so the line's own lot sync
                    # sees them in agreement and leaves this claim alone.
                    await waiting.pop(0).update(
                        planned_qty=line_qty,
                        lot=line_lot,
                        source_location=line_source_location,
                        reservation=reservation,
                    )
                else:
                    await TransferLine.create(
                        transfer=self,
                        transfer_plan=plan,
                        product_variant=plan.product_variant,
                        planned_qty=line_qty,
                        uom=plan.uom,
                        lot=line_lot,
                        owner=plan.owner,
                        description=plan.description,
                        packaging=plan.packaging_id,
                        packaging_qty=await plan.packs_for(reservation.quantity),
                        source_location=line_source_location,
                        dest_location=plan.dest_location or plan.transfer.dest_location,
                        reservation=reservation,
                    )
            if reservations:
                newly_reserved += 1
                # Whatever is STILL unreserved keeps a row, so the grid goes on covering the
                # whole demand — the rule `TransferPlan.explode` follows. Any waiting rows
                # left over are collapsed into one carrying that balance: reserving 4 of a
                # 10-unit row leaves 6 to wait, not a second empty 10.
                await self.fetch_related("lines")
                await plan.compute_line_totals()
                outstanding = plan.unreserved_quantity
                if waiting:
                    keep, extra = waiting[0], waiting[1:]
                    if extra:
                        await TransferLine.delete(extra)
                    if outstanding > 0:
                        await keep.update(planned_qty=outstanding)
                    else:
                        await TransferLine.delete([keep])
                    await self.fetch_related("lines")
                else:
                    await self._create_unreserved_lines(plan, quantity=outstanding)

        # Update state based on reservations
        await self._check_availability()
        await self.save()

        total, covered = await self._demand_coverage()
        return {
            "applicable": True,
            "total": total,
            "covered": covered,
            "short": total - covered,
            "newly_reserved": newly_reserved,
            "lot_blocked": lot_blocked,
        }

    @staticmethod
    def lot_blocked_hint(outcome):
        """The one shortfall reason a row cannot show for itself, or "".

        Un-lotted on-hand stock is invisible on the demand row — the row simply reads
        "awaiting stock" while the goods are sitting there — so this reason is worth a
        sentence. Every other reason (no stock, already reserved elsewhere, waiting on its
        own supply order) is what the row's own Availability already says, and repeating
        it per record is what made the old message grow with the order.
        """
        lot_blocked = outcome.get("lot_blocked") or []
        if not lot_blocked:
            return ""
        return " " + t(
            "Some stock is on hand but has no lot/serial number, so it cannot be "
            "reserved: {details}. Assign lots via an inventory adjustment.",
            details=summarize_list(f"{qty:g} × {product}" for product, qty in lot_blocked),
        )

    async def action_reserve_stock(self):
        """Set aside on-hand stock for this transfer — the Reserve Stock button.

        Returns a notification saying what the click actually did. Its length is fixed:
        the counts are the message, and which rows are short is the Lines list's job.
        """
        outcome = await self.reserve_available_stock()
        if not outcome.get("applicable"):
            return None

        total, covered, short = outcome["total"], outcome["covered"], outcome["short"]
        if not short:
            return {
                "type": "notify",
                "color": "green",
                "title": t("Stock reserved"),
                "message": t_plural("All {total} line is reserved.",
                                    "All {total} lines are reserved.", count=total, total=total),
            }

        if outcome["newly_reserved"]:
            message = t_plural(
                "Reserved {covered} of {total} line. {short} still awaiting stock.",
                "Reserved {covered} of {total} lines. {short} still awaiting stock.",
                count=total,
                covered=covered,
                total=total,
                short=short,
            )
        else:
            message = t_plural(
                "No more stock could be reserved. {short} of {total} line is still "
                "awaiting stock.",
                "No more stock could be reserved. {short} of {total} lines are still "
                "awaiting stock.",
                count=total,
                short=short,
                total=total,
            )
        return {
            "type": "notify",
            "color": "orange",
            "title": t("Partly reserved") if covered else t("Nothing reserved"),
            "message": message + self.lot_blocked_hint(outcome),
        }

    async def _note_lot_blocked_stock(self, plan, source_location, lot_blocked):
        """Record un-lotted on-hand stock that reservation had to skip.

        A lot/serial-tracked product with stock that has no lot assigned (e.g.
        stock received before tracking was enabled) is on hand yet unreservable —
        reserve_stock() skips lotless levels for tracked products. Surfacing the
        quantity lets action_reserve_stock explain the real reason instead of the
        generic "no stock" message. Searches the source location subtree, mirroring
        reserve_stock's hierarchical scan.
        """
        StockLevel = get_model("StockLevel")
        Location = get_model("Location")

        await plan.product_variant.fetch_related("product")
        if plan.product_variant.product.tracking not in ("Lot", "Serial"):
            return

        # Descendants by materialised ID path, not by name prefix: names are not unique
        # across companies (every warehouse has a "WH/Stock") and a location legitimately
        # named "A/B" forges a level that isn't there.
        loc_ids = (
            await Location.filter(
                await child_of(Location, source_location), location_type="Storage"
            )
            .values_list("id", flat=True)
            .all()
        )
        loc_ids = list(loc_ids) or [source_location.id]

        qty = (
            await StockLevel.filter(
                product_variant=plan.product_variant,
                location__in=loc_ids,
                lot__isnull=True,
            ).sum("quantity")
            or 0
        )
        if qty > 0:
            lot_blocked.append((plan.product_variant.name, qty))

    async def run_auto_reserve_waiting(cls):
        """Cron: attempt stock reservation for all Waiting and partially-reserved transfers.

        Runs daily — the catch-all behind arrival, which already hands out what a receipt or
        a finished manufacturing order brings in (`_hand_out_arrivals`). Targets Waiting
        (zero reservations) and Ready (partial reservations) outbound/internal transfers.
        """
        if not await get_model("Configuration").get_config("inventory_auto_reserve_cron"):
            return
        await cls._reserve_in_turn(Q())

    async def reserve_waiting_for(cls, variant_ids):
        """Give stock that just became free to the transfers waiting on these products,
        in turn — the unassigned half of arrival."""
        if not variant_ids:
            return
        await cls._reserve_in_turn(Q(plans__product_variant__in=list(variant_ids)))

    async def _reserve_in_turn(cls, scope):
        """Reserve the waiting outbound/internal transfers matching `scope`, one at a time
        in RESERVATION_ORDER, each taking what it can — so the turn order IS who gets scarce
        stock. One transfer's failure never blocks the rest."""
        Transfer = get_model("Transfer")
        transfers = (
            await Transfer.filter(
                scope,
                state__in=["Waiting", "Ready"],
                # DIRECTION, not move_type: move_type has no "Outbound" (its values are
                # Receipt/Delivery/Internal/Dropship), so filtering it on the direction's
                # words swept internal transfers only and never reserved a delivery.
                transfer_type__direction__in=["Outbound", "Internal"],
            )
            .order_by(*RESERVATION_ORDER)
            .prefetch_related("transfer_type")
            .all()
        )
        seen = set()
        unexpected = 0
        traceback_logged = False
        for transfer in transfers:
            if transfer.id in seen:
                continue
            seen.add(transfer.id)
            try:
                async with savepoint():
                    await transfer.fetch_related("transfer_type", "plans", "lines")
                    if transfer.transfer_type.reservation_policy == "None":
                        continue
                    # Batch sweep: the outcome is nobody's to read here. "No stock yet" is
                    # precisely why the transfer is still Waiting; only genuine errors
                    # surface below.
                    await transfer.reserve_available_stock()
            except Exception:
                # Don't let one transfer block the rest. Aggregate failures instead of
                # logging one line per transfer — a sweep over thousands of under-stocked
                # or misconfigured transfers must not flood the log. The first failure
                # carries a traceback for debugging; the rest are counted below.
                unexpected += 1
                if not traceback_logged:
                    logger.exception(
                        "Auto stock reservation failed for transfer %s (further "
                        "failures this run are counted, not logged)",
                        transfer.name,
                    )
                    traceback_logged = True

        if unexpected:
            logger.info("Auto stock reservation: %s transfer(s) failed.", unexpected)

    # ------------------------------------------------------------------ arrival

    async def _is_arrival(self):
        """Whether validating this transfer brings goods into stock that orders may be
        waiting on: any leg of a flow that starts by receiving (a receipt, a customer
        return, the later legs of a multi-step receipt). Manufacturing adds its own
        finished-goods legs."""
        legs = await self._chain_leg_ids()
        head = await get_model("Transfer").filter(id=legs[0] if legs else self.id).prefetch_related("transfer_type").first()
        if head and head.transfer_type and head.transfer_type.direction == "Inbound":
            return True
        # A transfer someone's demand was promised from (a resupply from another warehouse)
        # is an arrival for that demand, whatever its direction.
        return await get_model("SupplyAssignment").filter(
            supply_transfer__in=legs or [self.id], state="Assigned").exists()

    async def _arrival_assignment_q(self):
        """The assignments the goods this transfer just delivered were promised to: those
        on any leg of its flow. Purchase adds the purchase lines it received."""
        return Q(supply_transfer__in=await self._chain_leg_ids() or [self.id])

    async def _hand_out_arrivals(self):
        """Hand out what this transfer just put into stock (see SupplyAssignment.hand_out)."""
        if not await self._is_arrival():
            return
        TransferLine = get_model("TransferLine")
        lines = await TransferLine.filter(transfer=self.id, done_qty__gt=0).prefetch_related(
            "product_variant", "dest_location").all()
        arrived = {}
        for line in lines:
            if not line.product_variant or not line.dest_location:
                continue
            if line.dest_location.location_type != "Storage":
                continue
            vid = line.product_variant.id
            arrived[vid] = arrived.get(vid, 0.0) + await line.get_qty_in_product_uom(line.done_qty)
        if arrived:
            await get_model("SupplyAssignment").hand_out(await self._arrival_assignment_q(), arrived)

    async def _stock_leg_plan(self, plan):
        """The plan of this demand that reserves from stock: on a multi-step flow, the same
        demand on the flow's first leg (the ship leg holds nothing). Matched by product and
        by the demand's own links, so two lines of one product stay two demands."""
        legs = await self._chain_leg_ids()
        if not legs or legs[0] == self.id:
            return plan
        TransferPlan = get_model("TransferPlan")
        await plan.fetch_related("product_variant")
        candidates = await TransferPlan.filter(transfer=legs[0], product_variant=plan.product_variant.id).all()
        if not candidates:
            return plan
        wanted = await plan.demand_link_vals()
        for candidate in candidates:
            if await candidate.demand_link_vals() == wanted:
                return candidate
        return candidates[0]

    async def action_unreserve_stock(self):
        """Release the stock this transfer holds — and keep its operation rows.

        It used to DELETE every line, which was how "nothing is reserved" got said back
        when a line only existed for stock that had been secured. Rows now exist for the
        whole demand whether or not stock is behind them, so deleting them said something
        else entirely: the same transfer showed one row reading 0/1 after confirmation and
        no rows at all after Unreserve, for the identical state. It also threw away the only
        rows a dedicated plan would ever get, leaving the transfer unpickable for good.

        So the claim goes and the work stays. The screen after Unreserve is the screen after
        confirmation with no stock, because it is the same situation.
        """
        if self.state not in ["Waiting", "Ready"]:
            raise UserError("Can only unreserve stock for waiting or ready transfers.")

        await self.fetch_related("transfer_type", "lines")

        # Skip receipts
        if self.transfer_type.move_type == "Receipt":
            raise UserError("Receipts do not have reservations.")

        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")

        # Release all reservations for this transfer
        await StockReservation.release_for_document("Transfer", self.id)

        # The rows stay; what they were holding does not. The lot goes with the claim — it
        # named the stock that particular reservation had secured, and that stock is back on
        # the shelf for anyone. `reservation=None` first and in the same write, so the line's
        # own lot sync sees the two already in agreement and does not try to re-reserve.
        lines = await TransferLine.filter(transfer=self).all()
        for line in lines:
            if line.reservation_id or line.lot_id:
                await line.update(reservation=None, lot=None)

        # Set state to Waiting (no reservations) — the full demand is now a shortfall,
        # so the Reserve button should reappear.
        self.state = "Waiting"
        self.is_fully_reserved = False
        await self.save()

        # Releasing stock is a significant change the user cannot see from here — the
        # goods go back on the shelf for other transfers. Confirm it, rather than
        # leaving the button looking like it did nothing.
        return {
            "type": "notify",
            "color": "blue",
            "title": t("Stock released"),
            "message": t("The stock held for this transfer is available again."),
        }

    async def unpacked_lines(self):
        """Lines with picked quantity that aren't in a package yet.

        What "Put in Pack" acts on: goods are packed once they've been picked, and a
        line already in a package is not packed a second time — that is what lets the
        action be pressed repeatedly to build one package per box.
        """
        await self.fetch_related("lines")
        return [
            line
            for line in (self.lines or [])
            if (line.done_qty) > 0 and not line.result_package_id
        ]

    async def suggested_package_type(self, lines=None):
        """The package type the goods themselves imply, when they agree on one.

        A line ordered in packs already names the box it ships in, so the obvious
        suggestion is that box. Disagreement means the operator picks — guessing one
        of several would silently rate the shipment against the wrong dimensions.
        """
        if lines is None:
            lines = await self.unpacked_lines()
        found = set()
        for line in lines:
            if not line.packaging_id:
                continue
            await line.fetch_related("packaging", "packaging__package_type")
            if line.packaging.package_type_id:
                found.add(line.packaging.package_type_id)
        if len(found) != 1:
            return None
        return await get_model("PackageType").filter(id=found.pop()).first()

    async def action_put_in_pack(self):
        """Open the Put in Pack wizard for this transfer."""
        if self.state not in ["Ready", "In Progress"]:
            raise UserError(t("Only a ready or in-progress transfer can be packed."))
        if not await self.unpacked_lines():
            raise UserError(t("Nothing to pack — record what you've picked first."))
        return {
            "type": "wizard",
            "model": "TransferPutInPackWizard",
            "title": "Put in Pack",
            "ctx": {
                "default_transfer": self.id,
                "active_id": self.id,
            },
        }

    async def action_validate(self):
        """Validate the transfer and create transfer moves."""
        if self.state not in ["Ready", "In Progress"]:
            raise UserError("Only ready or in-progress transfers can be validated.")

        # Prevent validating chain transfers that are still pending
        if self.chain_state == "Pending":
            await self.fetch_related("origin_transfer")
            origin_name = self.origin_transfer.name if self.origin_transfer else "previous transfer"
            raise UserError(
                t(
                    "This transfer is waiting for {origin} to be completed. "
                    "Chain transfers must be processed in order.",
                    origin=origin_name,
                )
            )

        await self.fetch_related("lines", "transfer_type", "warehouse")

        # When the goods moved — one moment for every line of the transfer, settled before
        # anything is recorded so a refused date changes nothing.
        when = await self._resolve_effective_date()

        await self._assert_reservation_policy_satisfied()

        # Catches transfers confirmed before the guard in action_confirm existed, and any
        # line whose location was cleared after confirmation.
        await self._assert_locations_resolvable()

        await self._ensure_locations_unfrozen()

        await self._validate_expired_lots()

        # Resolve lot_name text fields to Lot records (receipts use text entry)
        await self._resolve_lot_names()

        # Check if any line has a done quantity to process
        has_done = any(line.done_qty > 0 for line in (self.lines or []))

        skip_wizard = self.ctx.get("skip_validate_wizard")

        if not has_done:
            # Nothing marked done: offer to mark all planned quantities done.
            if skip_wizard:
                raise UserError("At least one line must have a done quantity.")
            # Return wizard action to let user choose (the wizard also carries the
            # backorder toggle when marking-all-done would leave a remainder).
            return {
                "type": "wizard",
                "model": "TransferValidateWizard",
                "title": "Mark Transfer Done",
                "ctx": {
                    "default_transfer": self.id,
                    "active_id": self.id,
                },
            }

        # A partial validation (some demand still undelivered) can flow the balance
        # into a backorder. The transfer type's backorder_policy decides how:
        #   Ask    → prompt the user (Create / No Backorder)
        #   Always → auto-create the backorder, no prompt
        #   Never  → drop the remainder, no prompt (e.g. dropship)
        policy = self.transfer_type.backorder_policy or "Ask"

        remainder = await self._backorder_remainder()
        is_partial = remainder > 0

        # Ask + partial + no decision yet → prompt. Programmatic callers set
        # skip_validate_wizard to bypass the prompt (falling back to create), or
        # pass create_backorder explicitly.
        if is_partial and policy == "Ask" and "create_backorder" not in self.ctx and not skip_wizard:
            return {
                "type": "wizard",
                "model": "TransferBackorderWizard",
                "title": "Create Backorder?",
                "ctx": {
                    "default_transfer": self.id,
                    "active_id": self.id,
                },
            }

        # A return's quantities can be edited after it was created: what it moves now must
        # still fit within what its original has left to return.
        if await self._return_is_capped():
            await self._assert_return_within_original(await self._moved_by_key())

        # Consume reservations for validated quantities
        await self._consume_reservations()

        # Record moves (creates TransferMove, updates StockLevels, CostLayers, StockLedger).
        # The date is on the record from here on, so whatever prices the moves (a purchase's
        # exchange rate) reads the day the goods arrived.
        self.effective_date = when
        # Stock-level writes refresh the reorder flags of what they touch; for a transfer
        # that is once for all its moves, not after each one.
        StockLevel = get_model("StockLevel")
        reorder_token = StockLevel.hold_reorder_refresh()
        try:
            await self._record_moves(when)
        except BaseException:
            await StockLevel.release_reorder_refresh(reorder_token, refresh=False)
            raise
        await StockLevel.release_reorder_refresh(reorder_token)

        # Create the backorder unless the policy forbids it or the user declined.
        # "Always" ignores any create_backorder decision; "Ask" honours it (default
        # True for the skip_validate_wizard / programmatic path).
        created_backorder = False
        if is_partial and policy != "Never":
            create_bo = True if policy == "Always" else self.ctx.get("create_backorder", True)
            if create_bo:
                await self._create_backorder()
                created_backorder = True
        if is_partial and not created_backorder:
            # The balance is dropped, not carried — so is what was held for it. Without this
            # a Done transfer kept those units reserved forever: "No Backorder", a Never
            # policy (dropship) and a manufacturing order's component pick all left stock
            # looking spoken for by a document that would never move it. (The backorder
            # path releases the same reservations before re-reserving them for its copy.)
            await get_model("StockReservation").release_for_document("Transfer", self.id)

        # Update chain transfers
        await self._update_chain_transfers()

        # Check for Push-trigger route steps (automatic downstream transfers)
        await self._check_route_triggers("Push")

        self.state = "Done"
        self.effective_date = when
        await self.save()

        # Goods that just reached stock go to the orders waiting on them now, not at the
        # next daily sweep: what was assigned to an order first, then everyone else in turn.
        # Elevated: it is this validation's own consequence, and it reads and reserves for
        # documents of apps the person validating may have no role in (a manufacturing
        # order's output, another team's delivery) — as the daily sweep always has.
        with elevate():
            await self._hand_out_arrivals()

    async def _resolve_effective_date(self):
        """The effective date this validation records every move at — the one the user set,
        else now — refused if no movement could have it.

        - `TransferMove.assert_datable`: not in the future, not inside the company's locked
          period (the same check every movement passes).
        - A leg of a multi-step route cannot precede the leg it continues, nor a return the
          transfer it returns: the goods were not there yet.
        - `CostLayer.assert_recostable`: a back date must leave the costs after it
          rebuildable — no revaluation of the product since (see there).
        """
        when = self.effective_date or utc_now()
        await self.fetch_related("company", "origin_transfer", "return_transfer")
        await get_model("TransferMove").assert_datable(when, self.company)
        for before, message in (
            (
                self.origin_transfer,
                "This transfer continues {previous}, which was completed {previous_date}. "
                "Its effective date cannot be earlier ({date}).",
            ),
            (
                self.return_transfer if self.is_return else None,
                "This return sends back goods from {previous}, which was completed "
                "{previous_date}. Its effective date cannot be earlier ({date}).",
            ),
        ):
            if before and before.state == "Done" and before.effective_date and when < before.effective_date:
                raise UserError(
                    t(
                        message,
                        previous=before.name,
                        previous_date=readable_datetime(before.effective_date),
                        date=readable_datetime(when),
                    )
                )
        if self.effective_date:
            CostLayer = get_model("CostLayer")
            seen = set()
            for line in self.lines or []:
                if line.done_qty <= 0 or line.product_variant_id in seen:
                    continue
                seen.add(line.product_variant_id)
                await line.fetch_related("product_variant")
                await CostLayer.assert_recostable(line.product_variant, self.company, when)
        return when

    async def _validate_expired_lots(self):
        """Block moves involving expired lots.

        Receipts: block receiving already-expired lots (prevents putting expired
        stock into inventory). Outbound/internal: block consuming expired lots.
        """
        today = await company_today(self.company_id)  # the day where the goods are moved
        is_receipt = self.transfer_type.move_type == "Receipt"

        for line in self.lines or []:
            if not line.lot:
                continue
            await line.fetch_related("lot")
            if not line.lot or not line.lot.expiration_date:
                continue
            if line.lot.expiration_date < today:
                if is_receipt:
                    raise UserError(
                        t(
                            "Lot '{lot}' is already expired "
                            "(expiry: {expiry}). "
                            "Cannot receive expired stock.",
                            lot=line.lot.name,
                            expiry=readable_date(line.lot.expiration_date),
                        )
                    )
                else:
                    raise UserError(t("Lot '{lot}' is expired and cannot be moved.", lot=line.lot.name))

    async def action_generate_lot_names(self):
        """Open the lot/serial name generation wizard."""
        if self.state not in ["Ready", "In Progress"]:
            raise UserError("Can only generate lot/serial names for ready or in-progress transfers.")

        return {
            "type": "wizard",
            "model": "LotGenerateWizard",
            "title": "Generate Lot/Serial Numbers",
            "ctx": {"default_transfer": self.id, "active_id": self.id},
        }

    async def _resolve_lot_names(self):
        """Resolve lot_name text fields to actual Lot records via get_or_create.

        Called during validation. For each line with lot_name but no lot:
        - Finds or creates a Lot record matching (name, product)
        - Carries the dates the operator read off the carton onto that Lot
        - Sets line.lot to the resolved Lot record

        `Lot.create` derives the rest from the product's shelf life, so a lot minted here
        arrives with its expiry, removal and alert dates already set even when the
        operator entered nothing.
        """
        Lot = get_model("Lot")

        for line in self.lines or []:
            if not line.lot_name or line.lot:
                continue
            if (line.done_qty) <= 0:
                continue

            await line.fetch_related("product_variant")
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product

            if not product or product.tracking == "None":
                continue

            # Only for a product that actually tracks expiry. The date columns stay on the
            # receipt for every line (a column is shown or hidden for the whole list, not
            # per row), so a stray entry on a non-expiry product must not stamp a date onto
            # its lot — that lot would then be swept up by FEFO and the expired-stock block.
            entered_dates = {}
            if product.use_expiration_dates:
                if line.lot_expiration_date:
                    entered_dates["expiration_date"] = line.lot_expiration_date
                if line.lot_manufacturing_date:
                    entered_dates["manufacturing_date"] = line.lot_manufacturing_date

            lot, created = await Lot.get_or_create(
                name=line.lot_name,
                product=product,
                defaults={
                    "lot_type": product.tracking,
                    **entered_dates,
                },
            )

            # A second receipt of a lot that already exists still knows its dates. Fill
            # the blanks it was missing, but never rewrite a date already on the record:
            # that lot may already have moved, and its expiry is what FEFO and the
            # expired-stock block have been reading.
            if not created:
                fill = {}
                if entered_dates.get("expiration_date") and not lot.expiration_date:
                    fill["expiration_date"] = entered_dates["expiration_date"]
                if entered_dates.get("manufacturing_date") and not lot.manufacturing_date:
                    fill["manufacturing_date"] = entered_dates["manufacturing_date"]
                if fill:
                    fill.update(
                        derive_expiry_dates(
                            product,
                            today=await company_today(self.company_id),
                            expiration_date=fill.get("expiration_date") or lot.expiration_date,
                            manufacturing_date=fill.get("manufacturing_date") or lot.manufacturing_date,
                            alert_date=lot.alert_date,
                            removal_date=lot.removal_date,
                        )
                    )
                    await lot.update(**fill)

            await line.update(lot=lot)

    async def _consume_reservations(self):
        """
        Consume reservations for validated quantities.

        Called during validation to mark reserved stock as consumed.
        Each TransferLine has a 1:1 link to its StockReservation.

        Quantities are converted from line's UoM to product's base UoM
        since reservations track quantities in base UoM.
        """
        await self.fetch_related("transfer_type")

        # Only consume for outbound (Delivery) and internal transfers
        if self.transfer_type.move_type == "Receipt":
            return
        if self.transfer_type.reservation_policy == "None":
            return

        lines = [line for line in self.lines or [] if line.done_qty > 0]
        if not lines:
            return
        # Everything the loop reads, for every line at once.
        await RecordList(lines).fetch_related("reservation", "uom", "product_variant__product")

        # Each consumption changes what its plan has allocated. Settled once, for the whole
        # transfer, when the loop is done — not recomputed after every line.
        async with recompute_at_end():
            for line in lines:
                if not line.reservation:
                    continue

                if line.reservation.state not in ["Reserved", "Partially Consumed"]:
                    continue

                # Convert quantity from line's UoM to product's base UoM
                qty_in_base_uom = await line.get_qty_in_product_uom(line.done_qty)

                to_consume = min(
                    qty_in_base_uom, line.reservation.quantity - line.reservation.quantity_consumed
                )
                if to_consume > 0:
                    await line.reservation.consume(to_consume)

    async def _record_moves(self, when=None):
        """Record moves for validated lines using TransferMove.record(), each at ``when`` —
        the transfer's effective date (now when not given).

        This is the single entry point for creating transfer moves and updating
        stock levels. For each line with done_qty > 0:
        1. Converts quantity from line's UoM to product's base UoM
        2. Applies storage rules for putaway (receipts only)
        3. Calls TransferMove.record() which creates the move, updates stock levels,
           and creates CostLayer/StockLedger entries
        """
        TransferMove = get_model("TransferMove")
        StorageRule = get_model("StorageRule")
        await self.fetch_related("lines", "transfer_type", "source_location", "dest_location")

        for line in self.lines or []:
            if line.done_qty <= 0:
                continue

            await line.fetch_related(
                "product_variant",
                "lot",
                "source_location",
                "dest_location",
                "uom",
                "owner",
                "source_package",
                "result_package",
                "transfer_plan",
            )
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product

            # Carry the acquisition unit cost the source document set on the plan
            # (e.g. a PO's net purchase price) into the move, so FIFO/Average value
            # incoming stock at what was paid instead of a stale standing cost. None
            # → TransferMove.record falls back to the product cost. Only incoming
            # plans set this; deliveries leave it None so COGS is drawn from layers.
            acquisition_cost = await self._acquisition_unit_cost(line)

            source_location = line.source_location or self.source_location
            dest_location = line.dest_location or self.dest_location

            # For receipts, check storage rules for putaway
            if self.transfer_type.move_type == "Receipt" and dest_location:
                storage_loc = await StorageRule.find_storage_location(
                    trigger_location=dest_location,
                    product=product,
                )
                if storage_loc:
                    dest_location = storage_loc

            # Convert quantity from line's UoM to product's base UoM
            qty_in_base_uom = await line.get_qty_in_product_uom(line.done_qty)

            # Return transfers use Internal move type so that location constraints
            # are satisfied regardless of direction (Customer→Stock or Stock→Supplier).
            base_move_type = self.transfer_type.move_type
            effective_move_type = "Internal" if self.is_return else base_move_type

            # Record the move (creates TransferMove, updates StockLevels, CostLayer, StockLedger)
            await TransferMove.record(
                product_variant=line.product_variant,
                quantity=qty_in_base_uom,
                source_location=source_location,
                dest_location=dest_location,
                move_type=effective_move_type,
                lot=line.lot,
                owner=line.owner,
                origin=self.name,
                transfer=self,
                unit_cost=acquisition_cost,
                source_package=line.source_package,
                result_package=line.result_package,
                move_date=when,
            )

    async def _acquisition_unit_cost(self, line):
        """The per-stock-unit cost an incoming line capitalizes, in company currency — the
        seam, answered here from what the source document set on the plan.

        None means "not supplied" and the cost engine falls back to the product cost. A
        module that knows the document behind the plan (a purchase) overrides this to price
        it on the day the goods actually arrive.
        """
        plan = line.transfer_plan
        if plan and plan.unit_cost:
            return plan.unit_cost
        return None

    async def _backorder_remainder(self):
        """Total undelivered demand that would flow into a backorder.

        Measured at the demand (plan) level — ``plan.quantity - plan.done_qty`` —
        which is exactly what ``_create_backorder`` uses to build the backorder's
        plans. This is more accurate than a line-level ``done_qty < planned_qty``
        check: a plan can be fully done on its exploded lines yet still carry an
        unreserved shortfall (demand that was never exploded into a line because no
        stock was available), and that shortfall must still become a backorder.

        Returns 0 when nothing is outstanding (a full validation).
        """
        await self.fetch_related("plans")
        total = 0
        # One query for every plan, not one per plan: `compute_line_totals` derives all three
        # values for a whole recordset in a single aggregate, which is the entire reason it is
        # written that way. Called row-by-row it issued one round trip per line.
        if self.plans:
            await RecordList(self.plans).hydrate_calculated_fields(only_fields={"exploded_quantity", "shortfall", "reserved_quantity", "unreserved_quantity", "done_qty"})
            await RecordList(self.plans).fetch_related("uom")
        for plan in self.plans or []:
            rounding = plan.uom.rounding if plan.uom else None
            remaining = plan.quantity - plan.done_qty
            if remaining > 0 and not is_zero(remaining, rounding=rounding):
                total += remaining
        return total

    async def _shortfall_after_mark_all_done(self):
        """Whether marking every line done would still leave undelivered demand.

        Used by the Mark-Transfer-Done wizard to decide whether to surface the backorder
        toggle: whatever Mark All Done would not fill in is what flows into a backorder.

        So it must ask exactly what `TransferValidateWizard.action_mark_all_done` asks —
        `_holds_reserved_stock`, of the LINE — because the two answers differ:

        * A transfer that reserves has its unreserved demand SKIPPED by Mark All Done (it
          will not tell a warehouse to ship goods it does not have), so what is not held is
          the remainder. Every unit has a row now, so counting rows would always say
          "nothing outstanding".
        * A transfer that reserves nothing — a receipt, a return, a `None`-policy type —
          has every line filled, and the only remainder is demand with no line at all.
          Asking what is HELD there called a fully-received receipt partial: nothing on it
          is ever reserved, so it offered a backorder for goods it was about to receive in
          full. (Harmless past the prompt — `_backorder_remainder` measures done quantity
          and found none outstanding — but the user was told otherwise.)
        """
        await self.fetch_related("plans", "lines", "transfer_type")
        lines = list(self.lines or [])
        reserves = lines[0]._holds_reserved_stock(self) if lines else False
        # One query for every plan, not one per plan: `compute_line_totals` derives all three
        # values for a whole recordset in a single aggregate, which is the entire reason it is
        # written that way. Called row-by-row it issued one round trip per line.
        if self.plans:
            await RecordList(self.plans).hydrate_calculated_fields(only_fields={"exploded_quantity", "shortfall", "reserved_quantity", "unreserved_quantity", "done_qty"})
            await RecordList(self.plans).fetch_related("uom")
        for plan in self.plans or []:
            if (plan.quantity) <= 0:
                continue
            rounding = plan.uom.rounding if plan.uom else None
            outstanding = plan.unreserved_quantity if reserves else plan.shortfall
            if outstanding > 0 and not is_zero(outstanding, rounding=rounding):
                return True
        return False

    async def _create_backorder(self):
        """Create backorder for remaining quantities.

        Creates a new transfer with TransferPlans for the remaining quantities.
        The backorder is auto-confirmed, which explodes plans into lines
        and creates new reservations.
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")

        # Relations copied onto the backorder below — ensure they're loaded
        await self.fetch_related(
            "transfer_type", "warehouse", "source_location", "dest_location", "contact",
            "origin_transfer",
        )

        # Release remaining reservations from this transfer
        # (consumed quantities were already removed in _consume_reservations)
        reservations = await StockReservation.filter(
            origin_model="Transfer",
            origin_id=self.id,
            state__in=["Reserved", "Partially Consumed"],
        ).all()

        for reservation in reservations:
            await reservation.release()

        # Create backorder with cleanup on failure
        backorder = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.source_location,
            dest_location=self.dest_location,
            contact=self.contact,
            scheduled_date=self.scheduled_date,
            **self.slot_carried_values(),
            backorder_of=self,
            # The remainder carries the same demand through the same slot of the same
            # flow, so it inherits this transfer's place in the chain: what fed this
            # leg feeds it, and what waited on this leg waits on it. Left detached
            # (the old behaviour) a short pick's balance walked into the packing zone
            # and stopped dead — nothing pointed at it, so completing it promoted
            # nothing and those units were stranded mid-warehouse.
            origin_transfer=self.origin_transfer,
            chain_state=self.chain_state,
        )

        try:
            has_plans = False

            # Calculate remaining quantities from plans (demand level)
            # Plans track the full demand; done_qty is computed from lines
            await self.fetch_related("plans")
            # One query for every plan, not one per plan: `compute_line_totals` derives all three
            # values for a whole recordset in a single aggregate, which is the entire reason it is
            # written that way. Called row-by-row it issued one round trip per line.
            if self.plans:
                await RecordList(self.plans).hydrate_calculated_fields(only_fields={"exploded_quantity", "shortfall", "reserved_quantity", "unreserved_quantity", "done_qty"})
            SupplyAssignment = get_model("SupplyAssignment")
            received = {}
            for plan in self.plans or []:
                await plan.fetch_related("product_variant", "source_location", "dest_location", "lot", "owner", "uom")
                if plan.done_qty > 0:
                    vid = plan.product_variant.id
                    received[vid] = received.get(vid, 0.0) + await plan.get_qty_in_product_uom(plan.done_qty)
                remaining = plan.quantity - plan.done_qty
                if remaining > 0:
                    carried = await TransferPlan.create(
                        transfer=backorder,
                        product_variant=plan.product_variant,
                        quantity=remaining,
                        uom=plan.uom,
                        source_location=plan.source_location,
                        dest_location=plan.dest_location,
                        lot=plan.lot,
                        owner=plan.owner,
                        description=plan.description,
                        packaging=plan.packaging_id,
                        # Packs follow what is LEFT, not what was originally ordered.
                        packaging_qty=await plan.packs_for(remaining),
                        # The remainder is the SAME demand as the plan it came from, so it
                        # keeps that plan's document links (sale/purchase line, MO). Without
                        # them the backorder is invisible to its source document.
                        **await plan.demand_link_vals(),
                    )
                    # The demand moved, so what was promised to it from incoming supply
                    # moves with it — it is still the same order waiting on those goods.
                    with elevate():
                        pending = await SupplyAssignment.filter(demand=plan.id, state="Assigned").all()
                        if pending:
                            await SupplyAssignment.update(pending, demand=carried[0].id)
                    has_plans = True

            # Auto-confirm the backorder so it explodes plans and reserves stock
            if has_plans:
                # And as SUPPLY: what this transfer was bringing in for others, beyond what
                # actually came, is now the backorder's to bring.
                await SupplyAssignment.carry_to_backorder("supply_transfer", self.id, backorder.id, received)
                await backorder.action_confirm()
            else:
                # No remaining quantities - delete the empty backorder
                await backorder.delete()
        except Exception:
            # Cleanup orphaned backorder on failure
            try:
                await backorder.delete()
            except Exception:
                pass  # Best effort cleanup
            raise

    async def _check_route_triggers(self, event):
        """Fire RouteSteps marked as `trigger=event` whose locations match
        this transfer. Replaces the former separate PushTrigger / PullTrigger
        models — push and pull rules are now configured directly on the
        owning Route as steps with `trigger="Push"` or `trigger="Pull"`.
        """
        RouteStep = get_model("RouteStep")
        await RouteStep.check_triggers(self, event)

    async def _resolve_source_document(self):
        """The originating document (this transfer's `origin`) that supply
        orders raised off it should reference — a sales order, MO, or
        replenishment reason.

        A chained supply transfer created without its own `origin` inherits the
        demand's source by walking up the `origin_transfer` chain. Deliberately
        never falls back to a transfer's own name: an internal `WH-OUT/…` /
        `WH-INT/…` code is not a meaningful Source on a PO. Returns
        ``None`` when there is genuinely no originating document.
        """
        current = self
        visited = set()
        while current is not None and current.id not in visited:
            if current.origin:
                return current.origin
            visited.add(current.id)
            await current.fetch_related("origin_transfer")
            current = current.origin_transfer
        return None

    async def _execute_supply_procurement(self):
        """For 'On Demand' products, resolve supply routes and dispatch procurement.

        Called during action_confirm() after pull triggers. Only fires for
        outbound/internal transfers (deliveries, MO component picks), never receipts.

        Uses transfer plans (not lines) to determine demand, because lines may
        not exist when there's no stock to reserve.
        """
        await self.fetch_related("transfer_type")
        if not self.transfer_type or self.transfer_type.direction == "Inbound":
            return

        await self.fetch_related("plans", "warehouse")
        if not self.plans:
            return

        # Group plans by (product, line route override). Plans with a route
        # override become their own group so they can be procured via the
        # explicit route, independent of other plans for the same product.
        #
        # MTO netting: procure only the demand that free stock did NOT already
        # cover. _explode_plans() ran earlier in action_confirm() and reserved
        # whatever stock was available, so each plan's `shortfall` is the still-
        # unmet demand. A plan fully covered by stock needs no supply order at
        # all — this is what stops an On-Demand product from raising a full-
        # quantity MO/PO in parallel with a stock-reserved delivery (the
        # double-procurement defect). `qty_by_plan` carries the netted quantity
        # down to the route handlers so they procure the shortfall, not the
        # full plan demand.
        product_plans = {}
        qty_by_plan = {}
        # Reserved quantity per variant across every leg of this flow, drawn down as the
        # plans below claim their coverage. Resolved lazily — a single-step transfer with
        # nothing demand-driven on it never queries at all.
        chain_reserved = {}
        for plan in self.plans:
            if (plan.quantity) <= 0:
                continue
            await plan.fetch_related("product_variant", "route")
            if not plan.product_variant:
                continue
            await plan.product_variant.fetch_related("product")
            product = plan.product_variant.product
            trigger = await self._plan_procurement_trigger(plan, product) if product else None
            if trigger not in DEMAND_DRIVEN_TRIGGERS:
                continue

            # Net against stock ACTUALLY reserved from free stock — the sum of
            # this plan's StockReservation rows, which is the source of truth for
            # "reserved from stock". A "None"-reservation-policy or skip_reservation
            # delivery creates unreserved lines that cover no real stock and hold
            # no reservations, so this correctly nets to zero coverage for them
            # (whereas plan.shortfall/exploded_quantity would count those unreserved
            # lines as covered and wrongly suppress the whole supply order).
            #
            # Done in the VARIANT's UoM throughout: reservations are stock-UoM rows, and
            # the supply documents this feeds (MO, PO, resupply transfer) are all raised in
            # the product's own UoM. Netting a Dozen-denominated demand against unit-
            # denominated reservations made a 10-dozen order for 120 units look covered by
            # 10 units on the shelf — no supply raised, delivery Ready on a twelfth of the
            # goods. See the UoM boundary note on TransferPlan.
            await product.fetch_related("uom")
            rounding = product.uom.rounding if product.uom else None
            demand = await plan.get_qty_in_product_uom()

            if trigger == DEDICATED_TRIGGER:
                # Dedicated supply belongs to the demand that raised it, so there is
                # nothing to net against: the whole demand is procured and the units
                # delivered are the ones raised for this order. `_explode_plans` left
                # this plan unreserved for the same reason, so no stock is being both
                # held and re-supplied.
                qty_by_plan[plan.id] = demand
            else:
                # Reservations live on the leg that PULLS FROM STOCK. On a multi-step
                # warehouse this transfer is the ship leg — `_create_chain_transfers`
                # moved its source to the end of the chain — so its own plans hold
                # nothing, and netting against them alone read as "no stock covers this"
                # and raised a full-quantity supply order for goods the pick leg had
                # already reserved. That is the double-procurement defect again, just
                # via the chain. Count what the whole flow holds for this variant.
                variant_id = plan.product_variant.id
                if variant_id not in chain_reserved:
                    chain_reserved[variant_id] = await self._chain_reserved_qty(variant_id)
                # Several plans can name the same variant, so each takes only what is
                # left after the ones before it — otherwise every one of them would
                # count the same reserved units as its own coverage.
                covered = min(chain_reserved[variant_id], demand)
                chain_reserved[variant_id] -= covered
                shortfall = demand - covered
                if shortfall <= 0 or is_zero(shortfall, rounding=rounding):
                    # Free stock already covers this plan — no supply order needed.
                    continue
                qty_by_plan[plan.id] = shortfall

            override_id = plan.route.id if plan.route else None
            key = (product.id, override_id)
            product_plans.setdefault(
                key,
                # The trigger travels with the group so a failure downstream can name the
                # setting that actually asked for the supply, rather than assuming one.
                {"product": product, "line_route": plan.route, "plans": [], "trigger": trigger},
            )["plans"].append(plan)

        for key, data in product_plans.items():
            product = data["product"]
            plans = data["plans"]
            line_route = data["line_route"]
            trigger = data["trigger"]

            # Per-line override wins; otherwise use the product's Supply routes
            if line_route and line_route.active and line_route.route_type == "Supply":
                supply_routes = [line_route]
            else:
                await product.fetch_related("routes")
                supply_routes = [r for r in (product.routes or []) if r.route_type == "Supply" and r.active]
            if not supply_routes:
                raise UserError(
                    t(
                        "Product '{product}' is set to '{trigger}' but has no supply method assigned. "
                        "Go to the product's Inventory tab and select a supply method (Buy, Manufacture, etc.).",
                        product=product.name,
                        trigger=trigger,
                    )
                )

            # A given demand is supplied ONE way — by the highest-priority supply route,
            # not all of them. Dispatching every route would, for a product carrying both
            # Buy and Manufacture (e.g. the auto-added default Buy + an explicit Manufacture),
            # create an MO *and* a PO for the same need (and the PO leg fails with "no
            # vendor"). Pick the single best route: lowest sequence wins, id breaks ties for
            # determinism. Mirrors Route.resolve_route's Supply semantics and the product
            # form's "Buy; else Manufacture" priority readout.
            chosen = sorted(supply_routes, key=lambda r: (r.sequence, r.id))[0]
            steps = await chosen.get_applicable_steps(product=product)
            if not steps:
                # A supply route that dispatches nothing leaves the demand unsupplied with
                # no order raised and nothing said — the customer's line simply never gets
                # made or bought. The two failures either side of this one (no supply route,
                # no bill of materials) already raise; this was the only silent one. The
                # two causes need different fixes, so name which it is.
                await chosen.fetch_related("steps")
                if not (chosen.steps or []):
                    raise UserError(
                        t(
                            "Supply route '{route}' has no steps, so nothing can be procured "
                            "for '{product}'. Add a step to the route (Buy, Manufacture, …).",
                            route=chosen.name,
                            product=product.name,
                        )
                    )
                raise UserError(
                    t(
                        "No step on supply route '{route}' applies to '{product}', so "
                        "nothing can be procured for it. Check the step conditions on that "
                        "route, or give the product a different supply method.",
                        route=chosen.name,
                        product=product.name,
                    )
                )
            for step in steps:
                # Procurement cascade: dispatching a supply route spawns the PurchaseOrder
                # (Buy) or ManufacturingOrder (Manufacture) that fulfils this demand — models
                # owned by purchase/mrp that the inventory user triggering the transfer has no
                # write access to. Authorization is the transfer action itself; the supply it
                # spawns is a trusted side-effect, so elevate just this cascade.
                with elevate():
                    await self._dispatch_supply_action(step, product, plans, qty_by_plan=qty_by_plan)

    async def _supply_demand_qty(self, plan, qty_by_plan):
        """Quantity a route handler should procure for one plan, in the product's UoM.

        When MTO netting supplied a per-plan map (`qty_by_plan`), procure the
        netted shortfall — the demand free stock did not already cover. When it
        is ``None`` (e.g. the reorder-rule replenishment path, which builds a
        fresh stub plan with no reservations), procure the plan's full demand.

        Always the PRODUCT's UoM, both ways: every supply document raised from this
        (MO, PO, resupply transfer) is denominated in the product's own UoM, so a plan
        expressed in some other unit has to be converted rather than passed through as
        a bare number.
        """
        if qty_by_plan is not None:
            return qty_by_plan.get(plan.id, 0) or 0
        return await plan.get_qty_in_product_uom()

    async def _procure_transfer(self, step, product, plans, qty_by_plan=None):
        """Supply the shortfall from another of our warehouses.

        The demand-driven counterpart of ReplenishmentRule's "Transfer" method: that one
        resupplies when stock falls below a minimum, this one when a customer order needs
        goods this warehouse does not have. Both end in the same internal transfer; only
        the trigger differs.
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")

        await step.fetch_related("source_location", "dest_location", "transfer_type")
        source_location = step.source_location
        if not source_location:
            raise UserError(
                t(
                    "Route step '{step}' resupplies '{product}' from another warehouse but "
                    "names no source location, so there is nowhere to draw the stock from.",
                    step=step.name or step.action,
                    product=product.name,
                )
            )

        total_qty = 0
        for plan in plans:
            total_qty += await self._supply_demand_qty(plan, qty_by_plan)
        if total_qty <= 0:
            return

        await self.fetch_related("warehouse", "company")
        transfer_type = step.transfer_type or await TransferType.get_internal_transfer_type(
            warehouse=self.warehouse
        )
        if not transfer_type:
            raise UserError(
                t(
                    "No internal transfer type is configured for {warehouse}, so the "
                    "resupply of '{product}' cannot be raised.",
                    warehouse=self.warehouse.name if self.warehouse else "",
                    product=product.name,
                )
            )

        resupply = await Transfer.create(
            transfer_type=transfer_type,
            warehouse=self.warehouse,
            source_location=source_location,
            dest_location=step.dest_location or self.source_location,
            # Due when the demand it serves is due: the resupply has to land before the
            # transfer that needs it goes out.
            scheduled_date=self.scheduled_date,
            **{**self.flow_carried_values(), "origin": self.origin or self.name},
            company=self.company,
        )
        await TransferPlan.create(
            transfer=resupply,
            product_variant=plans[0].product_variant if plans else None,
            quantity=total_qty,
        )
        # The resupply belongs to the demand that raised it.
        await get_model("SupplyAssignment").assign_procured(plans, qty_by_plan, supply_transfer=resupply)
        if step.auto_confirm:
            await resupply.action_confirm()
        return resupply

    async def procure_added_demand(self, plan, quantity):
        """Dispatch supply for `quantity` of demand ADDED to `plan` after confirmation.

        `_execute_supply_procurement` answers "what does this whole transfer still need",
        netting demand against what stock already covers. That question has one answer at
        confirm time and the wrong answer afterwards: an MO or PO already in flight holds
        no reservation, so re-asking it re-procures demand that is already being supplied.
        This asks the narrow question instead — supply exactly these extra units — which
        is what growing a confirmed order's line, or adding a new one, actually needs.

        No-op for a product that isn't demand-driven: a stocked line is served from the
        shelf and its shortfall is a stock problem, not a supply order.
        """
        if (quantity or 0.0) <= 0:
            return
        await plan.fetch_related("product_variant", "product_variant__product", "route")
        product = plan.product_variant.product if plan.product_variant else None
        if not product:
            return
        trigger = await self._plan_procurement_trigger(plan, product)
        if trigger not in DEMAND_DRIVEN_TRIGGERS:
            return

        # Same resolution `_execute_supply_procurement` performs for a plan group: the
        # line's route override wins, else the product's highest-priority Supply route.
        line_route = plan.route
        if line_route and line_route.active and line_route.route_type == "Supply":
            supply_routes = [line_route]
        else:
            await product.fetch_related("routes")
            supply_routes = [r for r in (product.routes or []) if r.route_type == "Supply" and r.active]
        if not supply_routes:
            raise UserError(
                t(
                    "Product '{product}' is set to '{trigger}' but has no supply method assigned. "
                    "Go to the product's Inventory tab and select a supply method (Buy, Manufacture, etc.).",
                    product=product.name,
                    trigger=trigger,
                )
            )
        chosen = sorted(supply_routes, key=lambda r: (r.sequence, r.id))[0]
        for step in await chosen.get_applicable_steps(product=product):
            await self._dispatch_supply_action(step, product, [plan], qty_by_plan={plan.id: quantity})

    async def _dispatch_supply_action(self, step, product, plans, qty_by_plan=None):
        """Dispatch a Supply route step to its handler.

        Extension point: modules add new action types by overriding this
        method via `__inherit__`, handling their own actions, and calling
        `super()._dispatch_supply_action(...)` for everything else.

        purchase_inventory handles "Buy". mrp handles "Manufacture". A new
        module adding "Subcontract" would inherit Transfer and override
        this method. No registries, no string lookups.
        """
        if step.action in ("Pull", "Push"):
            # Pull/Push are creation triggers handled elsewhere in the chain
            # (route chain creation, push/pull triggers); they don't dispatch
            # procurement here.
            return
        if step.action == "Transfer":
            return await self._procure_transfer(step, product, plans, qty_by_plan=qty_by_plan)
        raise UserError(
            t(
                "Product '{product}' requires action '{action}' but no module is installed that handles it.",
                product=product.name,
                action=step.action,
            )
        )

    async def _slot_family(self):
        """Every transfer occupying this transfer's slot in the chain, oldest first.

        One hop of a flow — the pick, the pack, the shipment — can end up spread over
        several records: validating it short leaves the balance in a backorder, which can
        itself be validated short. They all carry the same demand across the same two
        locations, so the chain treats them as one slot: they share predecessors, they
        share followers, and the quantity that reaches the next hop is their total.
        """
        Transfer = get_model("Transfer")

        # Up to the original, bounded so a corrupt cycle can't spin forever.
        root = self
        seen = {self.id}
        while root.backorder_of_id and root.backorder_of_id not in seen:
            seen.add(root.backorder_of_id)
            parent = await Transfer.filter(id=root.backorder_of_id).skip_calculated_fields().first()
            if not parent:
                break
            root = parent

        # Then down through every backorder raised off it, however deep.
        family = [root]
        ids = {root.id}
        frontier = [root.id]
        while frontier:
            children = (
                await Transfer.filter(backorder_of__in=frontier)
                .skip_calculated_fields()
                .order_by("id ASC")
                .all()
            )
            fresh = [child for child in children if child.id not in ids]
            ids.update(child.id for child in fresh)
            family.extend(fresh)
            frontier = [child.id for child in fresh]

        return family

    async def _slot_done_by_variant(self, transfers):
        """Total quantity `transfers` actually moved, per product variant.

        Counts completed work only — `self` included, because it is mid-validation and
        about to be marked Done by the caller. A sibling with quantities typed in but not
        yet validated has moved nothing, and must not inflate what the next hop expects.
        """
        totals = {}
        for transfer in transfers:
            if transfer.id != self.id and transfer.state != "Done":
                continue
            await transfer.fetch_related("plans")
            # This transfer's plans, not self's — one aggregate per transfer rather than one
            # per plan.
            if transfer.plans:
                await RecordList(transfer.plans).hydrate_calculated_fields(only_fields={"exploded_quantity", "shortfall", "reserved_quantity", "unreserved_quantity", "done_qty"})
            for plan in transfer.plans or []:
                await plan.fetch_related("product_variant")
                if plan.product_variant:
                    vid = plan.product_variant.id
                    totals[vid] = totals.get(vid, 0) + plan.done_qty
        return totals

    async def _update_chain_transfers(self):
        """Hand what this transfer actually moved to the next hop of the flow.

        Propagates ONE hop. Each leg pushes its own result forward as it is validated,
        so a leg that has not run yet is left alone: walking further used to overwrite
        the shipment's demand with the packing leg's done quantity — zero, since the
        packing had not happened — leaving a three-step delivery reading "0 to ship"
        and flagged Ready while its goods were still in the packing zone.

        The unit of propagation is the SLOT, not the record (see `_slot_family`): what
        arrives at the next hop is everything this slot moved, minus whatever the next
        hop has already carried onward. So a backorder picked days later still tops its
        follower back up, and a follower that has already gone gets a sibling raised for
        the balance instead of the goods being stranded.
        """
        Transfer = get_model("Transfer")

        family = await self._slot_family()
        arrived = await self._slot_done_by_variant(family)

        followers = await Transfer.filter(
            origin_transfer__in=[transfer.id for transfer in family]
        ).order_by("id ASC").all()
        if not followers:
            return

        # What the next hop has already carried onward — the balance is what is left for
        # it to move. Without this the second delivery into a slot would overwrite the
        # first instead of adding to it.
        completed = [follower for follower in followers if follower.state == "Done"]
        settled = await self._slot_done_by_variant(completed)
        outstanding = {
            vid: (arrived.get(vid, 0) - settled.get(vid, 0))
            for vid in set(arrived) | set(settled)
        }

        open_followers = [f for f in followers if f.state not in ("Done", "Cancelled")]

        if open_followers:
            for follower in open_followers:
                await self._promote_follower(follower, outstanding)
            return

        # The next hop has already run and the goods this slot just delivered have nowhere
        # to go. Raise another pass at that hop rather than leaving them where they landed.
        # Only off a COMPLETED leg: a cancelled one was called off deliberately and must
        # not resurrect itself.
        if completed and any(qty > 0 for qty in outstanding.values()):
            await self._fork_follower(completed[-1], outstanding)

    async def _promote_follower(self, follower, outstanding):
        """Release `follower` to move `outstanding`, re-reserving against what arrived."""
        StockReservation = get_model("StockReservation")
        TransferLine = get_model("TransferLine")
        TransferPlan = get_model("TransferPlan")

        await follower.update(chain_state="Ready")

        for plan in await TransferPlan.filter(transfer=follower).all():
            await plan.fetch_related("product_variant")
            if plan.product_variant and plan.product_variant.id in outstanding:
                await plan.update(quantity=max(outstanding[plan.product_variant.id], 0))

        # Re-explode against the stock that has actually landed at this hop's source.
        await follower.fetch_related("lines")
        if follower.lines:
            await StockReservation.release_for_document("Transfer", follower.id)
            lines = await TransferLine.filter(transfer=follower).all()
            if lines:
                await TransferLine.delete(lines)

        await follower._explode_plans()

        # The predecessor has just handed this leg its goods, so for a DEDICATED ("To
        # Order") plan its own supply has arrived — which `_explode_plans` cannot know:
        # asked at confirm time the answer is no, so it takes the no-reservation path by
        # design and would leave this leg unreserved forever. `supply_arrived=True` is
        # exactly this case ("the goods it caused to be ordered are on the shelf now"),
        # and the shelf here is this leg's own source location.
        #
        # Without it a two-step receipt of a To Order component stopped dead between its
        # legs: the receipt went Done, the internal transfer sat Waiting with the stock
        # standing at its source, and no button on it could do anything — Reserve is the
        # speculative path, which a dedicated plan refuses on purpose.
        if follower.state in ("Waiting", "Ready"):
            await follower.reserve_available_stock(supply_arrived=True)

        await follower._check_availability()
        await follower.save()

    async def _fork_follower(self, template, outstanding):
        """Another pass at a hop whose transfer has already been completed.

        Same two locations, same flow, same slot — recorded as a backorder of the leg it
        repeats so the slot stays one family and the goods keep moving down the chain.
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        await template.fetch_related(
            "transfer_type", "warehouse", "source_location", "dest_location", "contact", "plans"
        )

        follower = await Transfer.create(
            transfer_type=template.transfer_type,
            warehouse=template.warehouse,
            source_location=template.source_location,
            dest_location=template.dest_location,
            contact=template.contact,
            scheduled_date=template.scheduled_date,
            **template.slot_carried_values(),
            origin_transfer=self,
            backorder_of=template,
            chain_state="Ready",
        )

        seen = set()
        for plan in template.plans or []:
            await plan.fetch_related("product_variant", "uom", "lot", "owner")
            if not plan.product_variant or plan.product_variant.id in seen:
                continue
            seen.add(plan.product_variant.id)
            quantity = outstanding.get(plan.product_variant.id, 0)
            if quantity <= 0:
                continue
            await TransferPlan.create(
                transfer=follower,
                product_variant=plan.product_variant,
                quantity=quantity,
                uom=plan.uom,
                owner=plan.owner,
                description=plan.description,
                packaging=plan.packaging_id,
                packaging_qty=await plan.packs_for(quantity),
                **await plan.demand_link_vals(),
            )

        await follower.fetch_related("plans")
        if not follower.plans:
            await follower.delete()
            return

        await follower._explode_plans()

        # The goods have landed at this leg's source, so a dedicated plan's own supply has
        # arrived — see `_promote_follower`, which explains why explode alone leaves it
        # unreserved.
        if follower.state in ("Waiting", "Ready"):
            await follower.reserve_available_stock(supply_arrived=True)

        await follower._check_availability()
        await follower.save()

    async def action_cancel(self):
        """Cancel the transfer.

        Cancelling is a PAPERWORK operation: it releases reservations and closes the
        records, and it never moves stock by itself. Goods a completed leg already
        carried into a staging location are physically on a pallet there, so bringing
        them back is a movement someone performs — `_return_staged_goods` raises the
        transfer for it rather than silently adjusting a quantity.

        Transfers in 'In Progress' state cannot be cancelled because they may have
        partially processed stock moves that cannot be cleanly rolled back.
        """
        if self.state == "Cancelled":
            return  # Idempotent: the cascades below can reach the same leg twice.
        if self.state == "Done":
            raise UserError("Cannot cancel a completed transfer.")
        if self.state == "In Progress":
            raise UserError(
                "Cannot cancel a transfer that is in progress. "
                "Complete the transfer first, then create a return if needed."
            )

        # Release any reservations
        StockReservation = get_model("StockReservation")
        await StockReservation.release_for_document("Transfer", self.id)
        # And the promises on incoming goods, both ways: what this transfer was bringing in
        # for others will not come, and the demand it carried no longer waits for anything.
        SupplyAssignment = get_model("SupplyAssignment")
        await SupplyAssignment.cancel_for(Q(supply_transfer=self.id) | Q(demand_transfer=self.id))

        # Claim the record BEFORE either cascade runs. Both of them can come back around
        # to this leg — a follower cancelling its own feeders reaches the very transfer
        # that cancelled it — and a leg that had not yet recorded its state ran the whole
        # body twice, raising two return movements for one stranded pallet.
        self.state = "Cancelled"
        await self.save()

        # Cancel downstream chain transfers, respecting propagate_cancel on the
        # route step that generated each next transfer. Transfers created without
        # a linked route step (legacy / direct chains) keep prior cascade behavior.
        await self.fetch_related("next_transfers")
        for next_transfer in self.next_transfers or []:
            if next_transfer.state == "Done":
                continue
            await next_transfer.fetch_related("route_step")
            should_cascade = True
            if next_transfer.route_step:
                should_cascade = bool(next_transfer.route_step.propagate_cancel)
            if should_cascade:
                await next_transfer.action_cancel()

        # Goods already brought this far have nowhere to go now — send them home.
        await self._return_staged_goods()

        # And stop the work that existed only to feed this leg.
        await self._cancel_upstream_feeders()

    async def _cancel_upstream_feeders(self):
        """Cancel the legs whose only purpose was to feed this one.

        Cancelling propagated downstream only, so cancelling a shipment left its pick
        and pack running: the warehouse kept working to stage goods for a delivery that
        no longer existed, and they piled up in the packing zone with nothing to move
        them. A feeder is cancelled only when EVERY leg it feeds has been cancelled —
        a pick merged across two orders is still serving the other one, and must not be
        called off with it.
        """
        Transfer = get_model("Transfer")

        family = await self._slot_family()
        feeder_ids = {
            member.origin_transfer_id for member in family if member.origin_transfer_id
        }

        for feeder_id in sorted(feeder_ids):
            feeder = await Transfer.filter(id=feeder_id).first()
            # Done work stands, and In Progress refuses cancellation on its own terms.
            if not feeder or feeder.state in ("Done", "Cancelled", "In Progress"):
                continue

            feeder_family = await feeder._slot_family()
            followers = await Transfer.filter(
                origin_transfer__in=[leg.id for leg in feeder_family]
            ).all()
            if any(follower.state != "Cancelled" for follower in followers):
                continue  # Still feeding live work elsewhere.

            await feeder.action_cancel()  # Walks further up on its own.

    async def _return_staged_goods(self):
        """Raise a movement bringing goods staged for this cancelled leg back.

        The stock a completed predecessor carried into the packing zone (or output) is
        physically there; cancelling the leg that was going to move it on does not put
        it back, and left alone it sits in a location no ordinary pick draws from. So a
        real transfer is raised for the return — an audited movement someone validates
        when they carry the goods back — never a silent quantity adjustment.

        Goods go back where THIS FLOW took them from: the source of the leg at the head
        of the chain. If that is outside the warehouse — a supplier, for a reception
        whose put-away was cancelled — no return is raised: the goods are legitimately
        at the dock, and sending them "back" would either undo the cancel or invent a
        vendor return, which is a different document with its own terms.
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")

        await self.fetch_related("source_location", "warehouse")
        if not self.source_location or not self.warehouse:
            return

        home = await self._chain_origin_location()
        if not home or home.location_type != "Storage" or home.id == self.source_location_id:
            return

        # What this chain delivered to our doorstep and nothing has carried onward.
        feeder = await Transfer.filter(id=self.origin_transfer_id).first() if self.origin_transfer_id else None
        if not feeder:
            return
        arrived = await self._slot_done_by_variant(await feeder._slot_family())
        moved_on = await self._slot_done_by_variant(await self._slot_family())
        stranded = {
            vid: arrived.get(vid, 0) - moved_on.get(vid, 0)
            for vid in arrived
            if arrived.get(vid, 0) - moved_on.get(vid, 0) > 0
        }
        if not stranded:
            return

        internal_tt = await TransferType.get_internal_transfer_type(warehouse=self.warehouse)
        if not internal_tt:
            return

        transfer = await Transfer.create(
            transfer_type=internal_tt,
            warehouse=self.warehouse,
            source_location=self.source_location,
            dest_location=home,
            scheduled_date=self.scheduled_date,
            **self.flow_carried_values(),
            procurement_trace={
                "source": "cancellation_return",
                "cancelled_transfer_id": self.id,
                "reason": f"Goods staged for {self.name}, which was cancelled",
            },
        )

        variants = {}
        for member in await feeder._slot_family():
            await member.fetch_related("plans")
            for plan in member.plans or []:
                await plan.fetch_related("product_variant", "uom", "owner")
                if plan.product_variant and plan.product_variant.id not in variants:
                    variants[plan.product_variant.id] = plan

        for vid, quantity in stranded.items():
            template = variants.get(vid)
            if not template:
                continue
            await TransferPlan.create(
                transfer=transfer,
                product_variant=template.product_variant,
                quantity=quantity,
                uom=template.uom,
                owner=template.owner,
                description=template.description,
                packaging=template.packaging_id,
                packaging_qty=await template.packs_for(quantity),
            )

        await transfer.fetch_related("plans")
        if not transfer.plans:
            await transfer.delete()
            return

        # Reserve against the staged stock and land on Ready, without re-announcing
        # demand (this moves goods that already exist; it orders nothing).
        #
        # `supply_arrived=True` for the same reason as `_promote_follower`: the goods are
        # ALREADY at this transfer's source — that is what "staged" means — so a dedicated
        # ("To Order") product's plan must not take the speculative path and refuse to
        # hold them. Without it a cancelled order's staged To Order goods sat in the
        # staging area with a Waiting transfer that could never move them home.
        await transfer._explode_plans()
        if transfer.state in ("Waiting", "Ready"):
            await transfer.reserve_available_stock(supply_arrived=True)
        await transfer._check_availability()
        await transfer.save()

    async def _chain_origin_location(self):
        """Where this flow first picked the goods up — the head leg's source."""
        Transfer = get_model("Transfer")

        head = self
        seen = {self.id}
        while head.origin_transfer_id and head.origin_transfer_id not in seen:
            seen.add(head.origin_transfer_id)
            parent = await Transfer.filter(id=head.origin_transfer_id).first()
            if not parent:
                break
            head = parent

        await head.fetch_related("source_location")
        return head.source_location

    def _effective_move_type(self):
        """Move type the recorded moves will actually carry.

        Returns record as Internal whichever way the goods travel (Customer->Stock for a
        customer return, Stock->Supplier for a vendor one), so their location requirements
        are Internal's — both sides. ``_record_moves`` applies the same substitution.
        """
        return "Internal" if self.is_return else self.transfer_type.move_type

    async def _assert_locations_resolvable(self):
        """Refuse to proceed when the moves this transfer will record have no location.

        Locations resolve late and by fallback — a plan/line uses ``plan.x or self.x``,
        and the header itself is only filled from the transfer type's defaults at create.
        So a type with no ``default_dest_location`` (or a header cleared by hand) produced
        a transfer that confirmed and reserved stock happily, then failed at Mark Done deep
        inside TransferMove's own location validation — by which point the demand lines were
        readonly and there was nowhere left to type the location. Both sides are checked
        here, symmetrically, while the user can still act on the form: against the demand
        plans before confirmation, and against the lines that are about to move after it.
        """
        await self.fetch_related("transfer_type", "source_location", "dest_location")

        move_type = self._effective_move_type()
        needs_source = move_type in ("Delivery", "Internal")
        needs_dest = move_type in ("Receipt", "Internal")
        if not (needs_source or needs_dest):
            return

        if self.state == "Draft":
            await self.fetch_related("plans")
            rows = [plan for plan in (self.plans or []) if plan.quantity > 0]
        else:
            await self.fetch_related("lines")
            lines = list(self.lines or [])
            # Before the validate wizard runs no line carries a done quantity yet, and
            # marking all done is what it offers — so every line is about to move.
            rows = [line for line in lines if line.done_qty > 0] or lines

        missing_source = []
        missing_dest = []
        for row in rows:
            await row.fetch_related("product_variant", "source_location", "dest_location")
            product = row.product_variant.name if row.product_variant else ""
            if needs_source and not (row.source_location or self.source_location):
                missing_source.append(product)
            if needs_dest and not (row.dest_location or self.dest_location):
                missing_dest.append(product)

        if not (missing_source or missing_dest):
            return

        def _names(missing):
            return summarize_list(dict.fromkeys(name for name in missing if name))

        problems = []
        if missing_source:
            problems.append(
                t("Source Location is not set on this transfer.")
                if len(missing_source) == len(rows)
                else t("Source Location is not set for: {products}.", products=_names(missing_source))
            )
        if missing_dest:
            problems.append(
                t("Destination Location is not set on this transfer.")
                if len(missing_dest) == len(rows)
                else t("Destination Location is not set for: {products}.", products=_names(missing_dest))
            )
        problems.append(
            t("Set it on the transfer, or per line, before continuing.")
            if len(problems) == 1
            else t("Set them on the transfer, or per line, before continuing.")
        )
        raise UserError(" ".join(problems))

    async def _ensure_locations_unfrozen(self):
        """Block transfers when source/destination locations are frozen by counts."""
        InventoryCount = get_model("InventoryCount")

        await self.fetch_related("source_location", "dest_location")
        locations = []
        if self.source_location:
            locations.append(self.source_location)
        if self.dest_location:
            locations.append(self.dest_location)

        await self.fetch_related("lines")
        for line in self.lines or []:
            await line.fetch_related("source_location", "dest_location")
            if line.source_location:
                locations.append(line.source_location)
            if line.dest_location:
                locations.append(line.dest_location)

        # One query for every location the transfer touches, not one per line.
        frozen = await InventoryCount.frozen_location_ids([location.id for location in locations])
        for location in locations:
            if location.id in frozen:
                await location.fetch_related("parent")
                raise UserError(
                    t(
                        "Location '{location}' is frozen by an active count.",
                        location=location.complete_name or location.name,
                    )
                )

    async def action_draft(self):
        """Reset to draft."""
        if self.state not in ["Cancelled"]:
            raise UserError("Only cancelled transfers can be reset to draft.")

        self.state = "Draft"
        await self.save()

    async def action_create_return(self):
        """Create Return button: make the reverse transfer and open it.

        An action answers the browser, which takes an action dict — never a record (a
        Transfer handed back here reached the JSON encoder and failed walking its
        relations). Code that wants the record itself calls `create_return_transfer`.
        """
        return_transfer = await self.create_return_transfer()
        return await get_action(model="Transfer", record_id=return_transfer.id)

    async def create_return_transfer(self):
        """Create the return of this done transfer: the same goods, source and destination
        swapped, in Draft. Returns the new Transfer."""
        if self.state != "Done":
            raise UserError("Can only create returns for done transfers.")

        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        await self.fetch_related(
            "transfer_type", "lines", "warehouse", "source_location", "dest_location", "contact"
        )

        # Create return transfer with swapped locations
        return_transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.dest_location,  # Swap
            dest_location=self.source_location,  # Swap
            contact=self.contact,
            is_return=True,
            return_transfer=self,
            origin=self.name,
        )

        # What is left to come back: what each line moved, less what this transfer's other
        # returns (drafts included) already take back. Offering the full quantity every time
        # let one delivery be returned again and again, each return conjuring stock.
        left = await self._returnable_by_key()
        if not any(qty > 1e-6 for qty in left.values()):
            raise UserError(
                t(
                    "Everything {transfer} moved has already been returned, or is on a return "
                    "that is still open.",
                    transfer=self.name,
                )
            )

        # Create plans for return quantities
        for line in self.lines or []:
            if (line.done_qty) <= 0:
                continue
            await line.fetch_related("product_variant", "uom", "lot", "owner", "transfer_plan")
            key = (line.product_variant_id, line.lot_id)
            take = min(await line.get_qty_in_product_uom(), left.get(key, 0.0))
            if take <= 1e-6:
                continue
            left[key] -= take
            quantity = await line.qty_from_product_uom(take)
            # A return is the original demand reversed, so it carries the same document
            # links. The document's delivered/received figure is a SIGNED read of the move
            # ledger — an inbound return move nets it back down — which only works when
            # the return's moves point at the same line.
            link_vals = await line.transfer_plan.demand_link_vals() if line.transfer_plan else {}
            await TransferPlan.create(
                transfer=return_transfer,
                product_variant=line.product_variant,
                quantity=quantity,
                uom=line.uom,
                lot=line.lot,
                owner=line.owner,
                description=line.description,
                packaging=line.packaging_id,
                # Packs follow what is actually going back.
                packaging_qty=await line.packs_for(quantity),
                **link_vals,
            )

        return return_transfer

    # ------------------------------------------------------------------ return caps
    # A return reverses goods its original transfer moved, so together the returns of one
    # transfer can bring back no more than it moved — per product and lot, in the product's
    # stock unit. Returns coming in from a customer reserve nothing, so nothing else stops
    # a second return of the same delivery: on hand simply grows by what never existed.

    async def _moved_by_key(self):
        """What this (done) transfer moved: {(variant id, lot id): stock-unit quantity}."""
        await self.fetch_related("lines")
        moved = {}
        for line in self.lines or []:
            if line.done_qty > 0:
                key = (line.product_variant_id, line.lot_id)
                moved[key] = moved.get(key, 0.0) + await line.get_qty_in_product_uom()
        return moved

    async def _returned_by_key(self, exclude_id=None):
        """What this transfer's live returns take back: a done return by what it moved, an
        open one by what it plans to (a return's backorder is a return of this transfer too,
        so a partly validated return and its remainder add up to what was asked)."""
        Transfer = get_model("Transfer")
        returns = Transfer.filter(return_transfer=self.id, state__neq="Cancelled")
        if exclude_id:
            returns = returns.filter(id__neq=exclude_id)
        returned = {}
        for ret in await returns.prefetch_related("lines", "plans").all():
            if ret.state == "Done":
                for line in ret.lines or []:
                    if line.done_qty > 0:
                        key = (line.product_variant_id, line.lot_id)
                        returned[key] = returned.get(key, 0.0) + await line.get_qty_in_product_uom()
            else:
                for plan in ret.plans or []:
                    if plan.quantity > 0:
                        key = (plan.product_variant_id, plan.lot_id)
                        returned[key] = returned.get(key, 0.0) + await plan.get_qty_in_product_uom()
        return returned

    async def _returnable_by_key(self, exclude_id=None):
        """What is still returnable from this transfer, by (variant id, lot id)."""
        returned = await self._returned_by_key(exclude_id=exclude_id)
        return {
            key: max(qty - returned.get(key, 0.0), 0.0)
            for key, qty in (await self._moved_by_key()).items()
        }

    async def _return_is_capped(self):
        """Whether this transfer is a reversal its original bounds. Every return that
        retraces a transfer is; an extension whose returns are bounded by a record of its
        own (and link to a transfer only for costing) says otherwise and calls super()."""
        return self.is_return and bool(self.return_transfer_id)

    async def _assert_return_within_original(self, taking):
        """Refuse a return whose ``taking`` ({(variant id, lot id): stock-unit quantity})
        exceeds what its original has left to return. The original's row is locked first,
        so two returns confirmed at once cannot each see the other as not yet counted.
        Callers check `_return_is_capped` first."""
        Transfer = get_model("Transfer")
        original = await Transfer.filter(id=self.return_transfer_id).select_for_update().first()
        if not original:
            return
        left = await original._returnable_by_key(exclude_id=self.id)
        for (variant_id, lot_id), qty in taking.items():
            available = left.get((variant_id, lot_id), 0.0)
            if qty > available + 1e-6:
                variant = await get_model("ProductVariant").filter(id=variant_id).first()
                lot = await get_model("Lot").filter(id=lot_id).first() if lot_id else None
                product = variant.name if variant else ""
                if lot:
                    product = f"{product} ({lot.name})"
                raise UserError(
                    t(
                        "Only {available} of {product} can still be returned from {transfer}: "
                        "the rest has already been returned or is on another open return.",
                        available=f"{available:g}",
                        product=product,
                        transfer=original.name,
                    )
                )

    async def _planned_by_key(self):
        """What this return plans to bring back, by (variant id, lot id), stock units."""
        await self.fetch_related("plans")
        taking = {}
        for plan in self.plans or []:
            if plan.quantity > 0:
                key = (plan.product_variant_id, plan.lot_id)
                taking[key] = taking.get(key, 0.0) + await plan.get_qty_in_product_uom()
        return taking
