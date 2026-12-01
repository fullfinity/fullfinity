# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import date

from fullfinity.engine.base import *


class EngineeringDocument(Model):
    """A versioned engineering document (drawing, spec, CAD, work instruction,
    certificate) attached to a BOM revision. Mirrors the BOM's versioning scheme —
    version, revision state, effectivity, and a supersede chain — and its release
    can be tied to the same ECO sign-off.

    The file itself reuses the core attachment filestore via the ``file`` field;
    this model only adds the PLM metadata the filestore has no place for.
    """

    _verbose_name = "Engineering Document"
    _name_field = "name"
    _track = True
    _collaborate = True
    _order_by = ["name ASC", "version DESC"]

    name = Char(max_length=255, required=True, description="Title")
    document_type = Selection(
        choices=["Drawing", "Specification", "CAD", "Work Instruction", "Certificate"],
        default="Drawing",
        description="Type",
    )
    file = File(description="File", public=False)

    version = Integer(default=1, readonly=True, description="Version")
    revision_state = Selection(
        choices=["Draft", "Active", "Superseded"],
        default="Draft",
        description="Revision",
        hint="Draft: not yet released.\nActive: current.\nSuperseded: replaced.",
    )
    effective_from = Date(description="Effective From")
    effective_to = Date(description="Effective To")

    bom = ManyToOne(
        "Bom",
        related_name="engineering_documents",
        on_delete="SET NULL",
        description="Bill of Materials",
        hint="The BOM revision this document belongs to.",
    )
    bom_version = Integer(nullable=True, readonly=True, description="BOM Version")
    previous_version = ManyToOne(
        "EngineeringDocument",
        related_name="next_versions",
        on_delete="SET NULL",
        description="Previous Version",
        hint="The document revision this one supersedes.",
    )
    eco = ManyToOne(
        "EngineeringChangeOrder",
        related_name="documents",
        on_delete="SET NULL",
        description="Source ECO",
        hint="Release this document together with the ECO that introduces it.",
    )
    company = ManyToOne(
        "Company",
        related_name="engineering_documents",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
        required=True,
    )

    async def _supersede_previous(self, on_date):
        """Mark the prior revision (if any) superseded as of a date."""
        if not self.previous_version_id:
            return
        prev = await get_model("EngineeringDocument").filter(id=self.previous_version_id).first()
        if prev and prev.revision_state != "Superseded":
            await prev.update(revision_state="Superseded", effective_to=on_date)

    async def action_release(self):
        """Release this document — Draft → Active — superseding the prior revision.
        Optionally, install the approvals app and configure an ApprovalRule with
        blocking_actions: ["action_release"]; the engine's generic gate then enforces
        the sign-off at the execute endpoint. Not required to run PLM."""
        if self.revision_state != "Draft":
            raise UserError("Only draft documents can be released.")
        eff = self.effective_from or date.today()
        await self._supersede_previous(eff)
        await self.update(revision_state="Active", effective_from=eff)

    async def action_draft(self):
        if self.revision_state == "Superseded":
            raise UserError("A superseded document cannot be reset to draft.")
        await self.update(revision_state="Draft")
