# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class BomOperation(Model):
    """
    BOM Operation - defines a production step in the routing.

    Operations are templates that create WorkOrders when a ManufacturingOrder
    is created from this BOM. Each operation specifies what work center to use
    and how long it takes.
    """

    _verbose_name = "BOM Operation"
    _order_by = ["sequence ASC", "id ASC"]

    bom = ManyToOne(
        "Bom",
        related_name="operations",
        required=True,
        description="Bill of Materials",
        on_delete="CASCADE",
    )
    name = Char(
        max_length=255,
        required=True,
        description="Operation Name",
        hint="E.g., 'Assembly', 'Welding', 'Quality Check'",
    )
    sequence = Integer(default=10, description="Sequence")

    # Operations that must finish before this one can start. Left empty on every
    # operation of a bill, the routing is the sequence — one operation after another,
    # which is what most routings are and what every bill authored before this field
    # existed means. The moment ONE operation on a bill names a predecessor, that bill
    # is read as a graph: operations naming nobody become starting points and run in
    # parallel. There is deliberately no switch to throw — the bill either states its
    # order or leaves it to the sequence, and a flag could only ever disagree with what
    # the operations actually say.
    blocked_by = ManyToMany(
        "BomOperation",
        through="FkBomOperationDependency",
        through_fields=("operation", "blocked_by"),
        related_name="blocks",
        description="Blocked By",
        hint="Operations that must finish before this one can start. Naming even one "
             "here makes the whole routing a graph: any operation with nothing named "
             "becomes a starting point and may run alongside the others.",
        filter="Q(bom=bom)",
    )

    work_center = ManyToOne(
        "WorkCenter",
        related_name="bom_operations",
        required=True,
        description="Work Center",
        on_delete="RESTRICT",
        hint="Work center where this operation takes place.",
    )

    # Timing (minutes)
    # Machines that can do this operation instead of the one named above. A shop with
    # three identical presses used to have to pick one on the bill, so every order
    # queued on that press while the other two stood idle — the routing said "this
    # machine" when it meant "a machine like this".
    alternative_work_centers = ManyToMany(
        "WorkCenter",
        through="FkBomOperationAlternative",
        through_fields=("operation", "work_center"),
        related_name="alternative_for_operations",
        description="Or Any Of",
        hint="Interchangeable machines. Planning gives the operation to whichever is "
             "free first; the one named above wins a tie.",
    )

    setup_time = Float(
        default=0.0,
        description="Setup Time (min)",
        hint="Time to set up the work center before production.",
    )
    duration_per_unit = Float(
        default=0.0,
        required=True,
        description="Duration per Unit (min)",
        hint="Time to process one unit of the finished product.",
    )
    cleanup_time = Float(
        default=0.0,
        description="Cleanup Time (min)",
        hint="Time to clean up after production.",
    )

    # Rich, operator-facing work instructions (steps + inline images), surfaced full-screen
    # on the shop-floor kiosk. Authored here on the operation so every work order generated
    # from this routing shows the same current instructions.
    worksheet = Text(
        description="Work Instructions",
        hint="Step-by-step instructions shown to the operator. Supports formatting and images.",
    )
    worksheet_document = File(
        description="Worksheet Document",
        hint="A PDF or drawing (spec sheet, exploded view) shown to the operator with the instructions of every work order planned from this operation.",
    )

    @Model.validate("duration_per_unit")
    async def validate_duration(self):
        if (self.duration_per_unit) < 0:
            raise UserError("Duration per unit cannot be negative.")

    def get_total_duration(self, quantity):
        """Calculate total expected duration for a given production quantity."""
        setup = self.setup_time
        per_unit = self.duration_per_unit
        cleanup = self.cleanup_time
        return setup + (per_unit * quantity) + cleanup


    @Model.validate("blocked_by")
    async def validate_no_dependency_cycle(self):
        """A routing that waits on itself never starts.

        Nothing downstream would raise — the scheduler would place what it can and the
        operations in the loop would simply sit at Pending forever, with no error and
        nothing on screen to say why.
        """
        await self.fetch_related("blocked_by")
        reachable = set()
        frontier = [op.id for op in (self.blocked_by or [])]
        BomOperation = get_model("BomOperation")
        while frontier:
            current = frontier.pop()
            if current in reachable:
                continue
            reachable.add(current)
            if current == self.id:
                raise ValidationError(
                    t("{operation} would end up waiting for itself.", operation=self.name)
                )
            operation = await BomOperation.filter(id=current).prefetch_related("blocked_by").first()
            if operation:
                frontier.extend(op.id for op in (operation.blocked_by or []))

    @Model.validate("blocked_by")
    async def validate_dependencies_share_the_bill(self):
        """An operation can only wait for one on the same bill — a routing is one
        product's, and a cross-bill link would make one order's progress depend on
        another product's work orders, which are never created together."""
        await self.fetch_related("blocked_by")
        for operation in self.blocked_by or []:
            if operation.bom_id != self.bom_id:
                raise ValidationError(
                    t("{operation} belongs to another bill of materials.",
                      operation=operation.name)
                )


class FkBomOperationDependency(Model):
    _verbose_name = "Operation Dependency"
    _unique_together = [("operation", "blocked_by")]

    operation = ManyToOne("BomOperation", related_name="dependency_links", on_delete="CASCADE")
    blocked_by = ManyToOne("BomOperation", related_name="blocking_links", on_delete="CASCADE")


class FkBomOperationAlternative(Model):
    _verbose_name = "Operation Alternative Work Center"
    _unique_together = [("operation", "work_center")]

    operation = ManyToOne("BomOperation", related_name="alternative_links", on_delete="CASCADE")
    work_center = ManyToOne("WorkCenter", related_name="operation_alternative_links", on_delete="CASCADE")
