# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


async def _variant_name(variant):
    if not variant:
        return ""
    await variant.fetch_related("product")
    return (variant.product.name if variant.product else None) or variant.name or ""


class EcoDiffData(Model):
    """Backend-for-frontend for the BOM revision diff. Reads ECOs and computes a
    before/after view of an ECO's proposed (or applied) component and operation
    changes against its source BOM. No data of its own."""

    _transient = True
    _verbose_name = "ECO Diff"

    @Model.client_callable
    async def ui_eco_list(self):
        """ECOs for the diff chooser (newest first), each with its product + state."""
        ECO = get_model("EngineeringChangeOrder")
        out = []
        for eco in await ECO.filter().order_by("id DESC").all():
            await eco.fetch_related("bom")
            product = None
            version = None
            if eco.bom:
                await eco.bom.fetch_related("product")
                product = eco.bom.product.name if eco.bom.product else None
                version = eco.bom.version
            out.append({
                "id": eco.id,
                "name": eco.name,
                "state": eco.state,
                "change_type": eco.change_type,
                "product": product or "",
                "version": version,
            })
        return out

    @Model.client_callable
    async def ui_diff(self, eco_id):
        """Before/after component and operation changes for one ECO."""
        ECO = get_model("EngineeringChangeOrder")
        eco = await ECO.filter(id=eco_id).first()
        if not eco:
            raise MissingError(t("ECO {eco_id} not found.", eco_id=eco_id))

        await eco.fetch_related("bom", "lines")
        src = eco.bom
        if not src:
            raise UserError("This ECO has no BOM.")
        await src.fetch_related("product", "lines", "operations")

        # Partition the proposed changes.
        removed_line_ids, updated_line_qty, added_components = set(), {}, []
        removed_op_ids, updated_ops, added_ops = set(), {}, []
        for line in eco.lines or []:
            if line.target == "Component":
                if line.change_action == "Remove" and line.bom_line_id:
                    removed_line_ids.add(line.bom_line_id)
                elif line.change_action == "Update" and line.bom_line_id:
                    updated_line_qty[line.bom_line_id] = line.quantity
                elif line.change_action == "Add" and line.component_variant_id:
                    added_components.append(line)
            else:
                if line.change_action == "Remove" and line.bom_operation_id:
                    removed_op_ids.add(line.bom_operation_id)
                elif line.change_action == "Update" and line.bom_operation_id:
                    updated_ops[line.bom_operation_id] = line
                elif line.change_action == "Add" and line.work_center_id:
                    added_ops.append(line)

        # Component rows.
        components = []
        for sl in src.lines or []:
            await sl.fetch_related("component_variant")
            name = await _variant_name(sl.component_variant)
            old_qty = sl.quantity
            if sl.id in removed_line_ids:
                components.append({"name": name, "old_qty": old_qty, "new_qty": None, "status": "Removed"})
            elif sl.id in updated_line_qty:
                components.append({"name": name, "old_qty": old_qty, "new_qty": updated_line_qty[sl.id], "status": "Updated"})
            else:
                components.append({"name": name, "old_qty": old_qty, "new_qty": old_qty, "status": "Unchanged"})
        for line in added_components:
            await line.fetch_related("component_variant")
            components.append({
                "name": await _variant_name(line.component_variant),
                "old_qty": None,
                "new_qty": line.quantity or 1.0,
                "status": "Added",
            })

        # Operation rows.
        operations = []
        for so in src.operations or []:
            await so.fetch_related("work_center")
            wc = so.work_center.name if so.work_center else ""
            if so.id in removed_op_ids:
                operations.append({"name": so.name, "old_wc": wc, "new_wc": None,
                                   "old_dur": so.duration_per_unit, "new_dur": None, "status": "Removed"})
            elif so.id in updated_ops:
                upd = updated_ops[so.id]
                new_wc = wc
                if upd.work_center_id:
                    await upd.fetch_related("work_center")
                    new_wc = upd.work_center.name if upd.work_center else wc
                operations.append({
                    "name": upd.operation_name or so.name, "old_wc": wc, "new_wc": new_wc,
                    "old_dur": so.duration_per_unit,
                    "new_dur": upd.duration_per_unit if upd.duration_per_unit is not None else so.duration_per_unit,
                    "status": "Updated",
                })
            else:
                operations.append({"name": so.name, "old_wc": wc, "new_wc": wc,
                                   "old_dur": so.duration_per_unit, "new_dur": so.duration_per_unit, "status": "Unchanged"})
        for line in added_ops:
            await line.fetch_related("work_center")
            operations.append({
                "name": line.operation_name or "New Operation",
                "old_wc": None, "new_wc": line.work_center.name if line.work_center else "",
                "old_dur": None, "new_dur": line.duration_per_unit, "status": "Added",
            })

        # Document changes carried by this ECO (Add a new doc, or Replace a prior one).
        EngineeringDocument = get_model("EngineeringDocument")
        documents = []
        for doc in await EngineeringDocument.filter(eco=eco.id).order_by("name ASC").all():
            documents.append({
                "name": doc.name,
                "document_type": doc.document_type,
                "version": doc.version,
                "status": "Replace" if doc.previous_version_id else "Add",
            })

        return {
            "eco": {"id": eco.id, "name": eco.name, "state": eco.state, "change_type": eco.change_type,
                    "reason": eco.reason or "", "effective_date": eco.effective_date.isoformat() if eco.effective_date else None},
            "product": src.product.name if src.product else "",
            "old_version": src.version,
            "new_version": (src.version or 1) + 1,
            "components": components,
            "operations": operations,
            "documents": documents,
        }
