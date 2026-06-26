from datetime import date

from fullfinity.engine.base import *


class EngineeringChangeOrder(Model):
    """A controlled, auditable change to a Bill of Materials.

    Lifecycle: Draft → In Review → Approved → Applied (or Cancelled). Applying the
    ECO clones the source BOM to the next revision, applies the proposed line and
    operation changes, supersedes the prior revision, and stamps effectivity.

    The *enforcement* of who may apply is delegated to the approvals framework:
    configure an ApprovalRule on this model with ``blocking_actions: ["action_apply"]``
    and the engine blocks application until the request is approved. No approval
    logic is hand-rolled here — the state field only tracks the lifecycle for users.
    """

    _verbose_name = "Engineering Change Order"
    _name_field = "name"
    _track = True
    _collaborate = True
    _order_by = ["id DESC"]

    name = Char(max_length=50, default="New", readonly=True, description="Reference")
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
    product = ManyToOne(
        "Product",
        related_name="ecos",
        description="Product",
        related_field="bom__product",
        store=False,
        on_delete="SET NULL",
    )
    change_type = Selection(
        choices=["Component", "Operation", "Quantity", "Other"],
        default="Component",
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
    )

    async def create(cls, records):
        result = await super().create(records)
        for eco in result:
            if not eco.name or eco.name == "New":
                await eco.update(name=f"ECO/{str(eco.id).zfill(5)}")
        return result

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

        eff = self.effective_date or date.today()

        # Partition the proposed changes by element kind and action.
        removed_line_ids, updated_line_qty, added_components = set(), {}, []
        removed_op_ids, updated_ops, added_ops = set(), {}, []
        for line in self.lines or []:
            if line.target == "Component":
                if line.change_action == "Remove" and line.bom_line_id:
                    removed_line_ids.add(line.bom_line_id)
                elif line.change_action == "Update" and line.bom_line_id:
                    updated_line_qty[line.bom_line_id] = line.quantity
                elif line.change_action == "Add" and line.component_variant_id:
                    added_components.append((line.component_variant_id, line.quantity or 1.0))
            else:  # Operation
                if line.change_action == "Remove" and line.bom_operation_id:
                    removed_op_ids.add(line.bom_operation_id)
                elif line.change_action == "Update" and line.bom_operation_id:
                    updated_ops[line.bom_operation_id] = line
                elif line.change_action == "Add" and line.work_center_id:
                    added_ops.append(line)

        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        BomOperation = get_model("BomOperation")

        # 1. Clone the BOM header into the next revision.
        new_boms = await Bom.create([{
            "product": src.product_id,
            "product_variant": src.product_variant_id,
            "type": src.type,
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

        # 2. Copy surviving lines (applying quantity updates), then add new ones.
        await src.fetch_related("lines", "operations")
        for sl in src.lines or []:
            if sl.id in removed_line_ids:
                continue
            await BomLine.create([{
                "bom": new_bom.id,
                "component_variant": sl.component_variant_id,
                "quantity": updated_line_qty.get(sl.id, sl.quantity),
                "uom": sl.uom_id,
                "sequence": sl.sequence,
                "company": sl.company_id,
            }])
        for variant_id, qty in added_components:
            await BomLine.create([{
                "bom": new_bom.id,
                "component_variant": variant_id,
                "quantity": qty,
            }])

        # 3. Copy surviving operations (applying updates), then add new ones.
        for so in src.operations or []:
            if so.id in removed_op_ids:
                continue
            upd = updated_ops.get(so.id)
            await BomOperation.create([{
                "bom": new_bom.id,
                "name": (upd.operation_name if (upd and upd.operation_name) else so.name),
                "sequence": so.sequence,
                "work_center": (upd.work_center_id if (upd and upd.work_center_id) else so.work_center_id),
                "setup_time": so.setup_time,
                "duration_per_unit": (
                    upd.duration_per_unit if (upd and upd.duration_per_unit is not None) else so.duration_per_unit
                ),
                "cleanup_time": so.cleanup_time,
                "note": so.note,
            }])
        for ao in added_ops:
            await BomOperation.create([{
                "bom": new_bom.id,
                "name": ao.operation_name or "New Operation",
                "work_center": ao.work_center_id,
                "duration_per_unit": ao.duration_per_unit or 0.0,
            }])

        # 4. Supersede the prior revision.
        await src.update(revision_state="Superseded", effective_to=eff)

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
