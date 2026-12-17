# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.currency_convert import amount_in

class BomMrp(Model):
    """Extension of Bom adding manufacturing detail: routing and the
    vendor when the work is subcontracted.

    There is no BoM "type" to set here. A bill on a non-kit product is a production bill by
    virtue of its product not being a kit, and whether the work is subcontracted follows
    from `subcontractor` being named. That replaced a `type` Selection carrying both
    questions, and with it a `PRODUCTION_BOM_TYPES` union every resolver had to remember to
    ask for — the omission that made a subcontracted product report "has no Bill of
    Materials" while one sat on it.
    """

    __inherit__ = "Bom"

    # Naming a vendor here IS what makes this a subcontracted bill — there is no separate
    # type saying so. Optional: left empty, the work is done in-house. A product built both
    # ways carries one bill per route, told apart by this field rather than by a `sequence`
    # number nobody chose (which is all a "Subcontract" type could offer when two vendors
    # were involved). The order that actually runs carries its own `subcontractor`, defaulted
    # from here, so a one-off change of who builds it does not touch the recipe.
    subcontractor = ManyToOne(
        "Contact",
        related_name="subcontract_boms",
        on_delete="SET NULL",
        description="Subcontractor",
        hint="Vendor that manufactures this product from components you supply. "
        "Leave empty for in-house production.",
    )

    # Declared explicitly (rather than left to the reverse relation auto-created from
    # BomOperation.bom) purely to opt into cloning: routing operations are owned steps of
    # the BoM, so duplicating a BoM must carry them over.
    operations = OneToMany(
        "BomOperation",
        related_name="bom",
        description="Operations",
        clone=True,
    )

    async def _rescale_for_unit(self, per_new):
        """An operation's Duration per Unit is per one unit OF THE BILL, so a bill moved from
        Units to Dozens takes twelve times as long per unit — its setup and cleanup, once per
        run, are unchanged."""
        await super()._rescale_for_unit(per_new)
        for operation in await get_model("BomOperation").filter(bom=self.id).all():
            if operation.duration_per_unit:
                await operation.update(duration_per_unit=operation.duration_per_unit * per_new)

    async def find_production_bom(cls, product, product_variant=None, **kwargs):
        """The BoM this product is MADE from — in-house or by a subcontractor.

        Kept as a named entry point because it says what the caller means (on-demand
        procurement, reorder-rule replenishment, the MO form's product effect, unbuild all
        ask this question), but it no longer filters: a bill on a non-kit product IS the
        production bill, so there is no kind to select and no union to forget. Keeps
        `find_bom`'s variant→template resolution order.
        """
        return await cls.find_bom(product=product, product_variant=product_variant, **kwargs)

    async def _explode_operation_nodes(self, quantity):
        """Fold work-center operation cost into the BoM cost/structure explosion.

        Each operation contributes ``(setup + per_unit×qty + cleanup)`` minutes at its
        work center's hourly rate. Durations are stored in minutes and ``cost_per_hour``
        is hourly, so minutes are divided by 60. Returns operation nodes (shown as tree
        rows alongside components) and their total cost.
        """
        BomOperation = get_model("BomOperation")
        operations = (
            await BomOperation.filter(bom=self).prefetch_related("work_center").order_by("sequence ASC", "id ASC").all()
        )
        nodes = []
        total = 0.0
        for op in operations:
            wc = op.work_center
            rate = wc.cost_per_hour if wc else 0.0
            minutes = op.get_total_duration(quantity)
            cost = (minutes / 60.0) * rate
            total += cost
            nodes.append(
                {
                    "kind": "Operation",
                    "variant_id": None,
                    "product_id": None,
                    "name": op.name if op.name else (wc.name if wc else t("Operation")),
                    "qty": minutes,
                    "uom": t("min"),
                    "unit_cost": rate,
                    "cost": cost,
                    "manufactured": False,
                    "children": [],
                }
            )
        return nodes, total

    # NOTE: creating a BoM writes nothing to its product — see the note on `Bom` in
    # inventory. This module used to force `track_inventory = True` for a Normal BoM,
    # purely to undo the base module's Kit hook forcing it False. Neither exists now:
    # a BoM records how a product is built, not whether the operator wants it stocked.

    async def routing_duration(self, quantity):
        """How long this routing takes for `quantity` — the longest path through it.

        Summing every operation is right only when they run one after another. A bill
        that declares dependencies can prepare two subassemblies at once, and adding
        their times together states a finish date the shop will beat every time, which
        then propagates into lead times and promised dates.
        """
        await self.fetch_related("operations")
        operations = list(self.operations or [])
        if not operations:
            return 0.0

        durations = {op.id: op.get_total_duration(quantity) for op in operations}

        declared = {}
        anything_declared = False
        for operation in operations:
            await operation.fetch_related("blocked_by")
            predecessor_ids = [p.id for p in (operation.blocked_by or [])]
            declared[operation.id] = predecessor_ids
            if predecessor_ids:
                anything_declared = True

        if not anything_declared:
            # A routing that declares nothing runs in sequence, so its length is the
            # sum — which is what this has always returned.
            return sum(durations.values())

        finish = {}

        def finish_of(operation_id, on_path=frozenset()):
            if operation_id in finish:
                return finish[operation_id]
            if operation_id in on_path:
                return 0.0  # a cycle is refused at save; never loop over one here
            longest_feed = 0.0
            for predecessor_id in declared.get(operation_id, ()):
                if predecessor_id in durations:
                    longest_feed = max(
                        longest_feed, finish_of(predecessor_id, on_path | {operation_id})
                    )
            finish[operation_id] = longest_feed + durations.get(operation_id, 0.0)
            return finish[operation_id]

        return max(finish_of(op.id) for op in operations)

    async def build_cost(self, variant, quantity, currency=None, company_id=None):
        """What it costs to build `quantity` of `variant` from this bill: material plus
        labour.

        Read from the bill rather than from a particular run, so the figure a
        by-product is valued at is the same whichever run produced it — a by-product
        whose cost moved with how long an operator happened to take that day would make
        its stock valuation depend on the shift it was made on. The components are the
        ones `variant` consumes (`lines_for`), each at its own cost.
        """
        await self.fetch_related("operations")

        material = 0.0
        for line, component in await self.lines_for(variant):
            if line.is_byproduct:
                continue
            material += line.quantity * (await component.get_cost_price() or 0.0)

        labour = 0.0
        for operation in self.operations or []:
            await operation.fetch_related("work_center", "work_center__currency")
            work_center = operation.work_center
            if not work_center:
                continue
            hours = operation.get_total_duration(quantity) / 60.0
            rate = hours * work_center.cost_per_hour
            if currency is not None:
                # The centre's rate is money in the CENTRE's currency; the cost being
                # built up is in the order's. Two independently-set currencies, so it
                # converts rather than being added across.
                rate = await amount_in(
                    rate, work_center.currency, currency, company_id=company_id
                )
            labour += rate

        # Material scales with the run; labour was already computed for `quantity`.
        bom_qty = self.quantity or 1.0
        return material * (quantity / bom_qty) + labour

    async def byproduct_cost_shares(self, variant):
        """``{bom_line_id: fraction}`` for the by-products that carry part of the cost when
        `variant` is made, plus the fraction left for the product itself under the key
        ``None``. A by-product limited to other variants comes off no run of this one, so it
        carries nothing of it."""
        shares = {}
        claimed = 0.0
        for line, _component in await self.lines_for(variant):
            if not line.is_byproduct:
                continue
            share = max(0.0, line.cost_share) / 100.0
            if share > 0:
                shares[line.id] = share
                claimed += share
        shares[None] = max(0.0, 1.0 - claimed)
        return shares
