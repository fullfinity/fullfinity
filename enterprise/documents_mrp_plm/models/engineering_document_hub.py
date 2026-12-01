# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

# The folder engineering files are filed into, shipped in this module's `data/` so a
# fresh install always resolves one (never only in `demo/`).
ENGINEERING_FOLDER = "documents_plm_engineering_folder"


class EngineeringDocumentHub(Model):
    """Files an engineering document's bytes into the Documents hub.

    Without this bridge, ``EngineeringDocument`` holds its own ``file`` and its own
    revision chain — which is exactly right for an Engineering install that has no
    Documents app. But when both are installed, the same drawing ends up stored
    twice, versioned twice, and searchable in one place but not the other.

    So with the bridge present, ``file`` becomes *intake only*: whatever is uploaded
    is handed to the hub, which owns the bytes and the version history, and the
    engineering record keeps what the hub has no notion of — the BOM revision it
    belongs to, its effectivity window, and release tied to ECO sign-off.

    The link is one-directional on purpose. Nothing engineering-specific is added to
    ``Document`` or its forms: an engineering drawing appears in Documents as an
    ordinary filed document, in an Engineering folder, and a Documents user is never
    shown BOM revisions or effectivity they have no context for. The PLM meaning
    stays on the PLM record.

    Successive engineering revisions of the same document become successive
    *versions of one hub Document* (followed through ``previous_version``), rather
    than a pile of unrelated files sharing a name — that single chain is the whole
    point of filing into the hub at all.
    """

    __inherit__ = "EngineeringDocument"

    document = ManyToOne(
        "Document",
        related_name="engineering_documents",
        on_delete="SET NULL",
        readonly=True,
        description="Filed As",
        hint="The document in the Documents hub that holds this file and its version history.",
    )

    async def create(cls, records):
        result = await super().create(records)
        for record in result:
            await record._file_into_hub()
            await record._sync_hub_status()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        # A new upload landed on the intake field — hand it to the hub. Guarded on a
        # truthy value so the `file=None` clearing below doesn't recurse.
        if vals.get("file"):
            for record in records:
                await record._file_into_hub()
        if "revision_state" in vals:
            for record in records:
                await record._sync_hub_status()
        return result

    # =========================================================================
    # FILING
    # =========================================================================

    async def _resolve_folder(self):
        """The Engineering folder, shipped in `data/`. Resolving by identifier rather
        than by name or "the first folder" keeps a renamed folder working and never
        grabs an arbitrary one."""
        Folder = get_model("DocumentFolder")
        folder = await Folder.filter(identifier=ENGINEERING_FOLDER).first()
        return folder.id if folder else None

    async def _resolve_hub_document(self):
        """The hub Document this engineering document's file belongs to.

        Follows the engineering supersede chain first: revision 2 of a drawing is a
        new *version* of the same hub Document as revision 1, not a second file with
        the same name. Only a document with no prior revision opens a new one."""
        if self.document_id:
            return await get_model("Document").filter(id=self.document_id).first()

        if self.previous_version_id:
            previous = await self.__class__.filter(id=self.previous_version_id).first()
            if previous and previous.document_id:
                return await get_model("Document").filter(id=previous.document_id).first()

        Document = get_model("Document")
        created = await Document.create([{
            "name": self.name,
            "folder": await self._resolve_folder(),
            "company": self.company_id,
            # The generic "filed from a business record" seam Documents already
            # offers — no PLM-specific column on Document.
            "res_model": "EngineeringDocument",
            "res_id": self.id,
        }])
        return created[0]

    async def _file_into_hub(self):
        """Move the uploaded file off the intake field and into the hub as a new
        version of the owning Document. Idempotent: no-ops when nothing is staged.

        The attachment is re-homed onto the hub's own intake field and snapshotted by
        the hub's own routine, so the bytes take exactly the path a file uploaded in
        the Documents app takes — same version record, same preview generation, same
        metadata denormalization. Reimplementing that here would be a second copy of
        the logic that drifts the first time the hub's changes."""
        Attachment = get_model("Attachment")
        att = await Attachment.filter(
            model="EngineeringDocument", record=self.id, field="file"
        ).first()
        if not att:
            return

        hub = await self._resolve_hub_document()
        if not hub:
            return

        # Hand the bytes to the hub's intake and let it snapshot them into a version.
        await Attachment.update([att], model="Document", record=hub.id, field="upload")
        await hub._snapshot_upload()

        # The hub owns the file now. Clearing the intake column with None detaches the
        # pointer without deleting the attachment (only "" deletes), which matters
        # because that attachment is now a version's retained bytes.
        await self.update(file=None, document=hub.id)

    async def _sync_hub_status(self):
        """Mirror the engineering revision state onto the hub document's lifecycle, so
        a drafted drawing doesn't read as approved to someone browsing Documents.

        Only these two states exist to map onto: a released revision is validated
        whether it is the current one or a superseded one — a superseded drawing was
        still genuinely approved, and marking it back to Draft would misrepresent it."""
        if not self.document_id:
            return
        hub = await get_model("Document").filter(id=self.document_id).first()
        if not hub:
            return
        status = "Draft" if self.revision_state == "Draft" else "Validated"
        if hub.status != status:
            await hub.update(status=status)

    async def action_open_hub_document(self):
        """Open this file where it actually lives, in the Documents app."""
        if not self.document_id:
            raise UserError("This document has no file filed into Documents yet.")
        return await get_action(model="Document", record_id=self.document_id)
