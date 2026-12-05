# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import date

from fullfinity.engine.base import *


class EngineeringChangeOrder(Model):
    """A controlled, auditable change to a Bill of Materials.

    Lifecycle: Draft → In Review → Approved → Applied (or Cancelled). Applying the
    ECO clones the source BOM to the next revision, applies the proposed line and
    operation changes, supersedes the prior revision, and stamps effectivity.

    The base control is that a BOM is only ever changed by applying an ECO —
    engineers hold READ-only access to BOMs and the apply writes the new revision
    under elevate(), so every change is captured on an auditable, diffable ECO
    record rather than a raw BOM edit. The state field tracks the lifecycle.

    Enforced multi-party sign-off is an *optional* layer, not a dependency of this
    app: install the approvals app and configure an ApprovalRule on this model with
    ``blocking_actions: ["action_apply"]``. The engine's generic gate then blocks
    application at the execute endpoint until the request is approved — no approval
    logic is hand-rolled here, and none is required to run PLM.
    """

    _verbose_name = "Engineering Change Order"
    _name_field = "name"
    _track = True
    _collaborate = True
    _order_by = ["id DESC"]
    # Numbered from the ECOs that exist, one series for the install — see `_numbering`.
    _numbering = {
        "name": {
            "when": "create",
            "sequence": "mrp_plm_eco_sequence",
            "date": None,
        },
    }

    # An ECO is editable only while it is a DRAFT. The moment it is submitted, it stops
    # being the author's working copy and becomes the thing other people are judging:
    # reviewers read a specific set of changes, and an approver signs off on that set. An
    # ECO that could still be edited afterwards would make the sign-off meaningless — the
    # BOM revision that gets cut need not be the one anybody approved — and it is precisely
    # that chain (proposal → review → approval → applied revision) this module exists to
    # keep auditable. Changing your mind is still possible; it just has to be visible, by
    # resetting to draft, which withdraws the proposal from review.
    #
    # `new_bom` is exempt because `action_apply` runs from the Approved (already frozen)
    # state and has to record the revision it produced. `state` is exempt so the lifecycle
    # transitions themselves can run. Every BOM revision write is done under elevate().
    _controlled_edits = [
        {
            "id": "submitted",
            "condition": "Q(state__in=['In Review', 'Approved'])",
            "exclusions": ["state", "new_bom"],
            "message": "This change has been submitted. Reset it to draft to make changes — "
                       "that withdraws it from review.",
        },
        {
            "id": "closed",
            "condition": "Q(state__in=['Applied', 'Cancelled'])",
            "exclusions": ["state"],
            "message": "This change is closed and kept as an audit record. Create a new "
                       "change order instead.",
        },
    ]

    name = Char(max_length=50, readonly=True, description="Reference")
    state = Selection(
        choices=["Draft", "In Review", "Approved", "Applied", "Cancelled"],
        default="Draft",
        description="Status",
    )
    bom = ManyToOne(
        "Bom",
        related_name="ecos",
        required=True,
        on_delete="RESTRICT",
        description="Bill of Materials",
        hint="The active BOM revision this change applies to.",
    )
    # STORED, not a read-through. The product is the axis an engineering change list is
    # actually read along ("what have we changed on this product"), and that means the
    # database has to be able to group and filter on it — a `store=False` passthrough has
    # no column, so it can be displayed but never queried, and picking it under Organize By
    # fails on a column that does not exist. Stored, the related-field machinery keeps it in
    # step with `bom` the same way a manufacturing order's company follows its warehouse.
    product = ManyToOne(
        "Product",
        related_name="ecos",
        description="Product",
        related_field="bom__product",
        store=True,
        on_delete="SET NULL",
    )
    # Derived from the lines, never typed in. A hand-set change type is a second
    # place to say what the change is, and the two drift apart the moment someone
    # adds an operation line to a change they first labelled "Component" — the
    # header then teaches the wrong mental model on the record it heads. Reading it
    # off the lines makes it a trustworthy at-a-glance summary in the list view.
    change_type = Selection(
        choices=["Component", "Operation", "Quantity", "Mixed", "Other"],
        default="Other",
        calculate="calc_change_type",
        store=True,
        readonly=True,
        description="Change Type",
    )
    reason = Text(description="Reason")
    effective_date = Date(
        description="Effective Date",
        hint="Date the new revision becomes effective. Defaults to the apply date.",
    )
    lines = OneToMany(
        "EcoLine",
        related_name="eco",
        description="Changes",
        clone=True,
    )
    new_bom = ManyToOne(
        "Bom",
        related_name="source_ecos",
        on_delete="SET NULL",
        readonly=True,
        description="New Revision",
        hint="The BOM revision produced when this ECO was applied.",
    )
    company = ManyToOne(
        "Company",
        related_name="ecos",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
        required=True,
    )

    @Model.calculate("lines", "lines__target", "lines__change_action")
    async def calc_change_type(self):
        for record in self:
            lines = record.lines or []
            if not lines:
                record.change_type = "Other"
                continue
            targets = {line.target for line in lines}
            if targets == {"Operation"}:
                record.change_type = "Operation"
            elif targets == {"Component"}:
                # Components only, and nothing added or removed — the shape of the
                # BOM is unchanged and only the numbers move.
                record.change_type = (
                    "Quantity"
                    if {line.change_action for line in lines} == {"Update"}
                    else "Component"
                )
            else:
                record.change_type = "Mixed"

    # =========================================================================
    # LIFECYCLE
    # =========================================================================

    async def action_submit(self):
        if self.state != "Draft":
            raise UserError("Only draft ECOs can be submitted for review.")
        await self.update(state="In Review")

    async def action_approve(self):
        if self.state != "In Review":
            raise UserError("Only ECOs in review can be approved.")
        await self.update(state="Approved")

    async def action_cancel(self):
        if self.state == "Applied":
            raise UserError("An applied ECO cannot be cancelled.")
        await self.update(state="Cancelled")

    async def action_draft(self):
        if self.state == "Applied":
            raise UserError("An applied ECO cannot be reset to draft.")
        await self.update(state="Draft")

    async def action_apply(self):
        """Clone the BOM to the next revision, apply the changes, and supersede the
        prior revision. This is the action an ApprovalRule should gate."""
        if self.state in ("Applied", "Cancelled"):
            raise UserError("This ECO has already been applied or cancelled.")

        await self.fetch_related("bom", "lines")
        src = self.bom
        if not src:
            raise UserError("This ECO has no BOM to change.")
        # Two change orders drafted against one revision: once the first is applied, the
        # revision the second names is history. Applying it anyway cut a new revision FROM
        # the superseded one — a second live branch of the bill that silently dropped
        # everything the first change did.
        if src.revision_state == "Superseded":
            raise UserError(t(
                "Revision {version} of this bill of materials has been replaced since this "
                "change was drafted. Point the change at the current revision and review "
                "it again before applying.",
                version=src.version,
            ))

        eff = self.effective_date or date.today()

        lines = list(self.lines or [])
        # An ECO must change *something*, but line changes are not the only kind: an
        # ECO that only releases a drawing against a new revision is a real workflow,
        # so documents count as content too.
        if not lines:
            await self.fetch_related("documents")
            if not self.documents:
                raise UserError(
                    "This change order has nothing to apply. Add a component change, an "
                    "operation change, or a document before applying it."
                )

        # A line that names no subject cannot be carried out. The line validator
        # already refuses these at the write, so reaching here means a line was
        # written around it (an import, an older record) — refuse the whole apply
        # rather than cutting a new BOM revision that quietly omits it.
        incomplete = [line for line in lines if line._missing_field_label()]
        if incomplete:
            detail = summarize_list(
                f"line {line.sequence} needs a {line._missing_field_label()}"
                for line in incomplete
            )
            raise UserError(t(
                "This change order has incomplete changes: {detail}.", detail=detail
            ))

        # Partition the proposed changes by element kind and action.
        removed_line_ids, updated_line_qty, added_components = set(), {}, []
        removed_op_ids, updated_ops, added_ops = set(), {}, []
        for line in lines:
            if line.target == "Component":
                if line.change_action == "Remove":
                    removed_line_ids.add(line.bom_line_id)
                elif line.change_action == "Update":
                    updated_line_qty[line.bom_line_id] = line.quantity
                else:  # Add
                    added_components.append((line.component_variant_id, line.quantity or 1.0))
            else:  # Operation
                if line.change_action == "Remove":
                    removed_op_ids.add(line.bom_operation_id)
                elif line.change_action == "Update":
                    updated_ops[line.bom_operation_id] = line
                else:  # Add
                    added_ops.append(line)

        # Every referenced line/operation must still be on the source BOM. A stale
        # reference (the BOM was edited after the ECO was drafted) would otherwise
        # match nothing and drop the change without a word.
        await src.fetch_related("lines", "operations")
        src_line_ids = {sl.id for sl in (src.lines or [])}
        src_op_ids = {so.id for so in (src.operations or [])}
        stale = (removed_line_ids | set(updated_line_qty)) - src_line_ids
        stale_ops = (removed_op_ids | set(updated_ops)) - src_op_ids
        if stale or stale_ops:
            raise UserError(
                "This change order references components or operations that are no longer "
                "on the bill of materials it targets. Reset it to draft and re-select them."
            )

        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        BomOperation = get_model("BomOperation")

        # Writing the new BOM revision is a system consequence of an authorized ECO
        # apply, not a standing engineer capability: plm_user has READ-only access to
        # BOMs, so a BOM is only ever mutated by applying an ECO — never edited
        # directly. Do the revision writes under elevate(). (If the approvals app is
        # installed, action_apply is already blocked upstream at the execute endpoint
        # until the ECO is signed off, so elevate never runs on an ungated change.)
        with elevate():
            # 1. Clone the BOM header into the next revision.
            # No kind to carry across: a bill no longer declares what to DO with itself.
            # Whether it explodes or builds is read from the product (`is_kit` is a related
            # field off `product__is_kit`), and the revision points at that same product —
            # so the new bill answers the question identically without copying anything.
            new_boms = await Bom.create([{
                "product": src.product_id,
                "product_variant": src.product_variant_id,
                "quantity": src.quantity,
                "uom": src.uom_id,
                "sequence": src.sequence,
                "active": True,
                "version": (src.version or 1) + 1,
                "revision_state": "Active",
                "effective_from": eff,
                "previous_version": src.id,
                "eco": self.id,
            }])
            new_bom = new_boms[0]

            # 2. Copy surviving operations (applying updates), then add new ones — first, so
            #    the lines below can be pointed at the revision's own operations.
            op_map = {}
            for so in src.operations or []:
                if so.id in removed_op_ids:
                    continue
                upd = updated_ops.get(so.id)
                copied = await BomOperation.create([{
                    "bom": new_bom.id,
                    "name": (upd.operation_name if (upd and upd.operation_name) else so.name),
                    "sequence": so.sequence,
                    "work_center": (upd.work_center_id if (upd and upd.work_center_id) else so.work_center_id),
                    "setup_time": so.setup_time,
                    "duration_per_unit": (
                        upd.duration_per_unit if (upd and upd.duration_per_unit is not None) else so.duration_per_unit
                    ),
                    "cleanup_time": so.cleanup_time,
                }])
                op_map[so.id] = copied[0].id
            for ao in added_ops:
                await BomOperation.create([{
                    "bom": new_bom.id,
                    "name": ao.operation_name or "New Operation",
                    "work_center": ao.work_center_id,
                    "duration_per_unit": ao.duration_per_unit,
                }])

            # 3. Copy surviving lines (applying quantity updates), then add new ones. A line is
            #    carried whole — which operation consumes it, whether it is a by-product and
            #    its share of the cost, which variants it is for and what it matches on. A
            #    revision that dropped any of them would build something else than the bill
            #    it revises, with nothing on the change order saying so.
            await src.fetch_related("lines", "lines__variant_values", "lines__matched_attributes")
            for sl in src.lines or []:
                if sl.id in removed_line_ids:
                    continue
                await BomLine.create([{
                    "bom": new_bom.id,
                    "component_variant": sl.component_variant_id,
                    "quantity": updated_line_qty.get(sl.id, sl.quantity),
                    "uom": sl.uom_id,
                    "sequence": sl.sequence,
                    "operation": op_map.get(sl.operation_id),
                    "is_byproduct": sl.is_byproduct,
                    "cost_share": sl.cost_share,
                    "variant_values": [["link", [v.id for v in sl.variant_values or []]]],
                    "matched_attributes": [["link", [a.id for a in sl.matched_attributes or []]]],
                }])
            for variant_id, qty in added_components:
                await BomLine.create([{
                    "bom": new_bom.id,
                    "component_variant": variant_id,
                    "quantity": qty,
                }])

            # 4. Supersede the prior revision — and retire it.
            #
            # `active=False` is what keeps the BOM list readable. Every applied ECO leaves
            # another revision of the same product behind, so without this the list grows a
            # duplicate row per change and the reader has to know which one is live. Archiving
            # is exactly the framework's word for "kept, but no longer in play": the standard
            # Active/Archived filter hides it by default and the Archived filter brings the
            # revision history back, with no bespoke default-filter plumbing.
            #
            # Nothing is lost. Archiving does not null references, so manufacturing orders
            # built on this revision still point at it and still read it; and `find_bom`
            # already resolves only `active=True`, non-superseded revisions, so resolution is
            # unchanged — this makes the list agree with what resolution was already doing.
            #
            # A FUTURE effective date is different: until that date the prior revision is the
            # one in force. Retiring it now left the resolver with only the not-yet-effective
            # revision, which it falls back to rather than resolve nothing — so orders raised
            # today were built to a bill that is not due until next month. It keeps running
            # with its window closed at `eff` (on that day the higher revision wins), and the
            # daily `retire_lapsed_revisions` job supersedes and archives it once it lapses.
            if eff > date.today():
                await src.update(effective_to=eff)
            else:
                await src.update(revision_state="Superseded", effective_to=eff, active=False)

        # 5. Release any engineering documents this ECO introduces onto the new
        #    revision — same transaction as the BOM rev bump, ties document release
        #    to the ECO sign-off.
        EngineeringDocument = get_model("EngineeringDocument")
        docs = await EngineeringDocument.filter(eco=self.id, revision_state="Draft").all()
        for doc in docs:
            await doc._supersede_previous(eff)
            await doc.update(
                revision_state="Active", effective_from=eff,
                bom=new_bom.id, bom_version=new_bom.version,
            )

        # 6. Record the result on the ECO.
        await self.update(state="Applied", new_bom=new_bom.id)
        return {"type": "reload"}

    async def action_view_new_bom(self):
        """Open the revision this ECO produced."""
        if not self.new_bom_id:
            raise UserError("This ECO has not been applied yet.")
        return await get_action(model="Bom", record_id=self.new_bom_id)
