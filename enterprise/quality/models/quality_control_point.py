# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class QualityControlPoint(Model):
    """The template: *what* to check, *where* it triggers, *how often*, and *what happens*
    when it isn't passed. A control point produces ``QualityCheck`` instances when goods reach
    its binding (a control location for inventory; an operation/work center for manufacturing,
    added by the ``mrp_quality`` bridge)."""

    _verbose_name = "Quality Control Point"
    _name_field = "name"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Title")

    # Which mechanism fires this point. The two are mutually exclusive — a point watches
    # goods moving through a location, or it watches an operation being worked — and
    # rendering both bindings at once left the author guessing which fields mattered.
    # Base knows only the inventory binding; `mrp_quality` contributes "Work Orders".
    applies_to = Selection(
        choices=["Inventory"],
        default="Inventory",
        required=True,
        max_length=20,
        description="Applies To",
        hint="Inventory: checks are raised on the transfer that brings goods to a control "
        "location and inspected when it is validated; failed goods are held there until "
        "they get a disposition.",
    )

    # --- What to check. Every filter is optional and blank means "no restriction".
    #     Products and Product Categories are ONE question — which goods — so a line
    #     matching either is in scope. Operations narrow that further (AND).
    products = ManyToMany(
        "Product",
        through="FkProductQualityControlPoint",
        related_name="quality_control_points",
        description="Products",
        hint="Check only these products. Leave blank for every product.",
    )
    product_categories = ManyToMany(
        "ProductCategory",
        through="FkProductCategoryQualityControlPoint",
        related_name="quality_control_points",
        description="Product Categories",
        hint="Check everything in these categories. Adds to Products rather than "
        "narrowing it — a line matching either list is checked.",
    )
    transfer_types = ManyToMany(
        "TransferType",
        through="FkTransferTypeQualityControlPoint",
        related_name="quality_control_points",
        description="Transfer Types",
        hint="Check only goods arriving at the control location on these kinds of transfer "
        "(Receipts, Internal). Leave blank for every transfer that delivers there.",
    )

    # --- Where it triggers: the inventory binding (the manufacturing binding -
    #     operation / work_center - is added by the mrp_quality bridge via __inherit__) ---
    control_location = ManyToOne(
        "Location",
        related_name="quality_control_points",
        description="Control Location",
        hint="Where goods are inspected: the transfer that brings goods here shows their "
        "checks and asks for them on Validate, and failed goods are held here until they "
        "get a disposition. Leave blank to cover every warehouse's Quality Control "
        "location (the middle stop of a Three-Step reception).",
        on_delete="SET NULL",
        # A physical shelf. A Group is a folder over other locations and holds nothing
        # itself; the virtual counterparts (customer, supplier, production) are ledger
        # endpoints a user never picks by hand.
        filter="Q(location_type='Storage')",
    )
    applies_at = Char(
        max_length=255,
        calculate="calc_applies_at",
        description="Checks Generated At",
        hint="The locations a blank Control Location resolves to right now. Goods arriving "
        "at one of these get a check; releasing them from it runs the gate.",
    )

    transfer_types_unreachable = Boolean(
        default=False,
        store=False,
        calculate="calc_transfer_types_unreachable",
        description="No Route Brings These Transfer Types Here",
        hint="None of the chosen transfer types delivers to the control location by "
        "default, so the point fires only on a transfer someone sends there by hand.",
    )

    # --- How to check ---
    check_type = Selection(
        choices=["Pass-Fail", "Measure", "Instruction"],
        default="Pass-Fail",
        required=True,
        max_length=20,
        description="Type",
        hint=(
            "Pass-Fail: a binary verdict.\n"
            "Measure: a reading checked against tolerance.\n"
            "Instruction: a step the operator acknowledges."
        ),
    )
    instruction = Text(
        description="What to Check",
        hint="Read verbatim by the operator in the inspection wizard, for every check type. "
        "Say what to inspect and what a pass looks like — a title alone ('Test 1') tells "
        "them nothing.",
    )
    # Explicitly nullable: Float defaults to 0.0, which made "no upper bound" indis-
    # tinguishable from "upper bound of zero" — an unconfigured Measure check then
    # accepted only a reading of exactly 0 and failed every real one. None means unbounded
    # on that side, so a one-sided tolerance ("at least 60") is expressible.
    tolerance_min = Float(nullable=True, description="Min Tolerance")
    tolerance_max = Float(nullable=True, description="Max Tolerance")
    uom = ManyToOne(
        "UoM",
        related_name="quality_control_points",
        description="Unit of Measure",
        on_delete="SET NULL",
    )

    # --- How often ---
    frequency = Selection(
        choices=["Every", "Periodic", "Random"],
        default="Every",
        required=True,
        max_length=20,
        description="Frequency",
    )
    # How many times this point has come up — every line or work order it matched, sampled
    # or not. Sampling keys on it (`should_generate`). It used to be read as "how many checks
    # exist", which only grows when a check IS generated: a 1-in-3 point fired on its first
    # line and then never again, and a Random point repeated one verdict forever.
    occasions = Integer(default=0, readonly=True, description="Occasions")
    frequency_value = Integer(
        default=1,
        description="Frequency Value",
        hint="Periodic: generate on every Nth line.\nRandom: percent chance 0-100.",
    )

    # --- Gating ---
    is_mandatory = Boolean(
        default=True,
        description="Mandatory",
        hint="A mandatory Block or Quarantine check must be recorded before the goods are "
        "received, and only a mandatory check can hold them. An optional one is still put "
        "in front of the operator — it just cannot stop the transfer.",
    )
    gate_policy = Selection(
        choices=["Block", "Warn", "Quarantine"],
        default="Block",
        required=True,
        max_length=20,
        description="On Open / Fail",
        hint=(
            "What an unresolved or failed check does to the goods.\n"
            "Block: nothing leaves the control location on that transfer until the check is resolved.\n"
            "Quarantine: the affected lines stay behind for a disposition and the rest of the transfer goes on without them.\n"
            "Warn: the result is recorded and the goods move anyway."
        ),
    )

    # --- Assignment ---
    team = ManyToOne(
        "QualityTeam",
        related_name="control_points",
        description="Team",
        default=lambda self: self._default_team(),
        on_delete="SET NULL",
    )
    responsible = ManyToOne(
        "User",
        related_name="quality_control_points",
        description="Responsible",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )

    active = Boolean(default=True, description="Active")

    @Model.validate("check_type", "tolerance_min", "tolerance_max")
    async def validate_measure_has_a_bound(self):
        """A Measure check with no bounds can never fail — `evaluate()` accepts any reading
        it is given, so the control point looks like an inspection while enforcing nothing.
        Require at least one bound rather than ship a check that always passes."""
        if self.check_type != "Measure":
            return
        low, high = self.tolerance_min, self.tolerance_max
        if low is None and high is None:
            raise ValidationError(
                t(
                    "A Measure check needs a Min or a Max tolerance — with neither, there "
                    "is nothing to measure the reading against."
                )
            )
        if low is not None and high is not None and high < low:
            raise ValidationError(
                t(
                    "Max Tolerance ({high}) is below Min Tolerance ({low}), so no reading "
                    "can ever pass.",
                    high=f"{high:g}",
                    low=f"{low:g}",
                )
            )

    @Model.ui_effect("applies_to")
    async def apply_binding_mode(self):
        """Clear the binding the other mode owns when the switch flips.

        Without this the fields merely hide: a point switched to Work Orders keeps the
        control location it was saved with, and matching is by FK — so it would keep firing
        on inventory transfers as well as work orders. The backend refuses to act on the
        stale side regardless (see `matches_binding`), but leaving the values behind means
        the form shows one thing and the record says another.
        """
        if self.applies_to != "Inventory":
            self.control_location = None
            self.transfer_types = [["clear", []]]

    def matches_binding(self, mode):
        """Is this point armed for `mode` ("Inventory" / "Work Orders")?

        Checked at both generators so a value left over from the other mode can never fire
        the wrong mechanism — clearing on switch keeps the data tidy, this keeps it correct
        for records saved before the switch existed, or written through the API.
        """
        return self.applies_to == mode

    async def _default_team(self):
        return await get_model("QualityTeam").resolve_default()

    def has_alternate_binding(self):
        """True when the point fires on something other than a location. Bridges that add a
        binding mode override this (``mrp_quality``: an operation / work center) so their
        points are not also swept up by the blank-location fallback below."""
        return False

    @Model.calculate("control_location")
    async def calc_applies_at(self):
        """Spell out where the point actually fires. A blank Control Location resolves to the
        warehouses' Quality Control locations — and to *nothing* when no warehouse has one, a
        no-op that used to be invisible until an operator wondered why validating a receipt
        did nothing."""
        fallback = None
        for record in self:
            if record.control_location_id:
                record.applies_at = record.control_location.name
                continue
            if fallback is None:
                fallback = await self._quality_locations_label()
            record.applies_at = fallback

    @Model.calculate("control_location", "transfer_types")
    async def calc_transfer_types_unreachable(self):
        """Does any chosen transfer type actually deliver to the control location?

        Checks are raised on the transfer that brings goods to the control location, and the
        Transfer Types filter is tested against THAT transfer. In a Three-Step reception the
        Receipts type ends at Input, so a point on Quality Control scoped to Receipts quietly
        never fires — the step that reaches Quality Control is an internal transfer. A warning
        rather than a refusal: a transfer can still be sent there by hand, and then the point
        is right. "Delivers by default" is the transfer type's own destination or a route
        step that uses the type to reach the location.
        """
        wanted = [
            r for r in self
            if r.applies_to == "Inventory" and r.control_location_id and (r.transfer_types or [])
        ]
        for record in self:
            record.transfer_types_unreachable = False
        if not wanted:
            return
        type_ids = sorted({tt.id for r in wanted for tt in r.transfer_types if tt.id})
        location_ids = sorted({r.control_location_id for r in wanted})
        reachable = set()
        if type_ids:
            with elevate():
                for tt in await get_model("TransferType").filter(
                    id__in=type_ids, default_dest_location__in=location_ids
                ).all():
                    reachable.add((tt.id, tt.default_dest_location_id))
                for step in await get_model("RouteStep").filter(
                    transfer_type__in=type_ids, dest_location__in=location_ids
                ).all():
                    reachable.add((step.transfer_type_id, step.dest_location_id))
        for record in wanted:
            record.transfer_types_unreachable = not any(
                (tt.id, record.control_location_id) in reachable
                for tt in record.transfer_types
                if tt.id
            )

    async def _quality_locations_label(self):
        """Label for the blank-Control-Location fallback: every warehouse's Quality Control
        location, or an explicit statement that there is none."""
        Warehouse = get_model("Warehouse")
        warehouses = (
            await Warehouse.filter(location_quality__isnull=False)
            .prefetch_related("location_quality")
            .all()
        )
        names = [w.location_quality.name for w in warehouses if w.location_quality]
        if not names:
            # Kept short deliberately — this is a Char(255) the form renders inline.
            return t(
                "Nowhere yet — pick a Control Location. Any location goods pass through "
                "works; Stock with Transfer Types set to Receipts needs no route change."
            )[:255]
        return ", ".join(names)[:255]

    def matches_line(self, product_id, category_id, transfer_type_id=None):
        """Is this line in scope? Requires ``products``, ``product_categories`` and
        ``transfer_types`` to be prefetched.

        Goods: blank on both lists means every product; otherwise the line qualifies by
        being in ``products`` **or** by its category being in ``product_categories`` — one
        question answered two ways, not two filters that have to agree.

        Operations: an independent narrowing — blank means every operation.
        """
        products = self.products or []
        categories = self.product_categories or []
        if products or categories:
            in_products = any(p.id == product_id for p in products)
            in_categories = any(c.id == category_id for c in categories)
            if not (in_products or in_categories):
                return False
        types = self.transfer_types or []
        if types and not any(tt.id == transfer_type_id for tt in types):
            return False
        return True

    async def sample(self, count=1):
        """Take the next ``count`` occasions of this point and say which are sampled.

        Returns one bool per occasion, in order, and advances the running count — the one
        place that count moves, for every generator (transfers here, work orders in the
        manufacturing bridge). Runs with the system's authority: the operator whose
        transfer or work order came up need not be allowed to edit control points.
        """
        start = self.occasions
        picks = [self.should_generate(start + i) for i in range(count)]
        if count:
            with elevate():
                await self.update(occasions=start + count)
        return picks

    def should_generate(self, occasion):
        """Deterministic sampling decision for the frequency policy.

        ``occasion`` is how many times this control point has already come up — a running
        count across every transfer and work order, NOT a line's position within one
        document. That distinction is the whole feature: keyed on the line index, "every
        20th" fired on index 0 of every transfer, so a warehouse receiving one line per
        receipt was sampled 100% of the time while believing it sampled 5%. Random was
        worse — with a constant index it returned the same verdict forever, so a control
        point was permanently on or permanently off rather than sampling at all.

        Deterministic (no RNG) so the decision never re-rolls if generation is retried.
        """
        if self.frequency == "Every":
            return True
        if self.frequency == "Periodic":
            n = self.frequency_value or 1
            return n > 0 and (occasion % n == 0)
        if self.frequency == "Random":
            pct = max(0, min(100, self.frequency_value))
            bucket = ((occasion + 1) * 2654435761 + (self.id or 0) * 40503) % 100
            return bucket < pct
        return True
