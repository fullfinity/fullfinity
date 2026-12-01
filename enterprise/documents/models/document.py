# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import base64
import secrets
from datetime import datetime, timedelta, timezone

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.fields import humanize_name, model_label


class Document(Model):
    """A governed record over a file in the shared Attachment store.

    A Document carries the folder, tags, owner, lifecycle status and version
    history; the bytes live once in the deduped filestore. It can hold a freshly
    uploaded file, point at an external URL (`Link`), stand in as a placeholder
    awaiting upload (`Requested`), or reference a business record it was filed
    from (`res_model`/`res_id`) — the "central hub" seam, no copy of the bytes.

    Uploading is intake-then-snapshot: a file dropped on the `upload` field is
    moved into a new `DocumentVersion` (see `_snapshot_upload`) and the intake
    column is cleared, so `upload` is never the durable home of a file."""

    _verbose_name = "Document"
    # Validated is a review label, not a lock. A validated document still takes new
    # versions — each one a kept DocumentVersion, so nothing is overwritten (the PLM bridge
    # files every new drawing revision onto its already-validated hub document) — and is
    # re-filed, re-tagged and archived freely. Nothing locks.
    _controlled_edits = []
    _name_field = "name"
    _collaborate = True
    _track = True
    _order_by = ["id DESC"]

    name = Char(max_length=255, required=True, description="Name")
    folder = ManyToOne(
        "DocumentFolder",
        related_name="documents",
        on_delete="SET NULL",
        description="Folder",
    )
    company = ManyToOne(
        "Company",
        related_name="documents",
        on_delete="CASCADE",
        description="Company",
        default=lambda self: get_user_company(self),
    )
    owner = ManyToOne(
        "User",
        related_name="owned_documents",
        on_delete="SET NULL",
        description="Owner",
        default=lambda self: (env_ctx.get().user.id if env_ctx.get().user else None),
        filter="Q(groups__identifier='core_internal')",
    )
    doc_type = Selection(
        choices=["File", "Link", "Requested"],
        default="File",
        description="Type",
    )
    status = Selection(
        choices=["Draft", "In Review", "Validated"],
        default="Draft",
        description="Status",
    )
    tags = ManyToMany(
        "DocumentTag",
        through="FkDocumentTag",
        related_name="documents",
        description="Tags",
    )

    # Write-only upload intake. The create/update override snapshots whatever is
    # dropped here into a DocumentVersion and nulls this column; it is never the
    # durable store of a file. Read/preview/download go through `file` below.
    upload = File(description="Upload File")
    # Read-only pointer to the current version's attachment (for preview and
    # download). Computed, never stored, so it can never trigger a File-field
    # replace that would delete version history.
    file = File(store=False, calculate="compute_file", description="File")

    url = Char(url=True, max_length=1024, description="Link URL")

    current_version = ManyToOne(
        "DocumentVersion",
        related_name="current_of",
        on_delete="SET NULL",
        description="Current Version",
    )
    versions = OneToMany("DocumentVersion", "document", description="Versions")
    version_count = Integer(
        aggregate=Count("versions"),
        store=True,
        description="Versions",
    )

    # Denormalized from the current version for fast list/search/card rendering.
    file_name = Char(max_length=255, description="File Name")
    file_size = Integer(default=0, description="Size")
    mimetype = Char(max_length=255, description="Type")

    # Preview dispatch (non-stored) — what the form's canvas shows.
    is_image = Boolean(store=False, calculate="compute_preview", description="Is Image")
    is_previewable_pdf = Boolean(store=False, calculate="compute_preview", description="Has PDF Preview")
    preview_pdf = File(store=False, calculate="compute_preview", description="Preview")

    # Polymorphic back-link to the business record this document was filed from
    # (invoice, expense, employee, …). The bytes are referenced in place, not
    # copied — this is what makes Documents a hub over the one store, not a silo.
    res_model = Char(max_length=255, description="Linked Model")
    res_id = Integer(nullable=True, description="Linked Record")
    # What a person reads for that link: the model's label and the record's name, never
    # the class name and a bare id.
    linked_model_label = Char(
        store=False, calculate="compute_linked_labels", description="Linked Model"
    )
    linked_record_label = Char(
        store=False, calculate="compute_linked_labels", description="Linked Record"
    )

    # Document-request fields (only when doc_type == "Requested").
    assigned_to = ManyToOne(
        "User",
        related_name="requested_documents",
        on_delete="SET NULL",
        description="Requested From (User)",
        filter="Q(groups__identifier='core_internal')",
    )
    request_email = Char(max_length=255, description="Requested From (Email)")
    requested_by = ManyToOne(
        "User",
        related_name="document_requests_made",
        on_delete="SET NULL",
        description="Requested By",
        filter="Q(groups__identifier='core_internal')",
    )

    # The secret in the upload link a request email carries (/documents/request/<token>).
    # Minted on the first send and cleared the moment the file arrives, so a fulfilled
    # request's link stops accepting files.
    request_token = Char(max_length=64, index=True, description="Request Link Token")
    request_sent_date = Datetime(description="Request Sent")

    # Extracted text for full-text search (filled by the indexing pass).
    content_index = Text(description="Indexed Content", searchable=True)

    active = Boolean(default=True, description="Active")

    @Model.calculate("current_version")
    async def compute_file(self):
        for record in self:
            record.file = record.current_version.file if record.current_version else None


    @Model.calculate("res_model", "res_id")
    async def compute_linked_labels(self):
        # One query per linked MODEL across the page, never one per document.
        ids_by_model = {}
        for record in self:
            if record.res_model and record.res_id:
                ids_by_model.setdefault(record.res_model, set()).add(record.res_id)

        model_labels = {}
        names = {}  # (model, id) -> label
        for model_name, ids in ids_by_model.items():
            try:
                Target = get_model(model_name)
            except ORMError:
                # The module that defines it is not installed (or was uninstalled since).
                model_labels[model_name] = humanize_name(model_name)
                for rid in ids:
                    names[(model_name, rid)] = t("Record #{id}", id=rid)
                continue
            model_labels[model_name] = model_label(Target)
            # A reader with no access to the linked model still sees which record it is.
            targets = []
            if Target.probe_access("read"):
                targets = await Target.filter(id__in=list(ids)).include_archived().all()
                # Inside a compute the loader leaves a label it cannot derive from a
                # column (a model with its own get_display_name) unhydrated; compute it
                # here for the whole set at once.
                if targets:
                    await targets.hydrate_calculated_fields(only_fields={"display_name"})
            for target in targets:
                names[(model_name, target.id)] = target.display_name
            missing = ids - {target.id for target in targets}
            if missing:
                # Not readable is not gone: a record hidden from this user by its access
                # rules still exists, and must not be reported as deleted.
                with elevate():
                    existing = {
                        r.id
                        for r in await Target.filter(id__in=list(missing))
                        .include_archived()
                        .with_fields("id")
                        .all()
                    }
                for rid in missing:
                    names[(model_name, rid)] = (
                        t("Record #{id}", id=rid) if rid in existing else t("(deleted)")
                    )

        for record in self:
            if record.res_model:
                record.linked_model_label = model_labels.get(
                    record.res_model, humanize_name(record.res_model)
                )
            else:
                record.linked_model_label = ""
            record.linked_record_label = (
                names.get((record.res_model, record.res_id), "")
                if record.res_model and record.res_id
                else ""
            )

    @Model.calculate("current_version", "mimetype")
    async def compute_preview(self):
        for record in self:
            mt = record.mimetype or ""
            record.is_image = mt.startswith("image/")
            record.preview_pdf = None
            record.is_previewable_pdf = False
            cv = record.current_version
            if cv:
                if mt == "application/pdf":
                    # Preview the PDF directly.
                    record.preview_pdf = cv.file
                    record.is_previewable_pdf = True
                elif cv.preview_attachment:
                    # Office source rendered to a cached PDF.
                    record.preview_pdf = cv.preview_attachment
                    record.is_previewable_pdf = True

    async def create(cls, records):
        user = env_ctx.get().user
        for record in records:
            # A request remembers who asked for it — the person its arrival is reported to.
            if record.get("doc_type") == "Requested" and not record.get("requested_by") and user:
                record["requested_by"] = user.id
        result = await super().create(records)
        for doc in result:
            await doc._apply_folder_default_tags()
            # A `File` field is persisted via a post-insert update (the attachment
            # needs the record id), so an upload set at create time is usually
            # snapshotted through the update path below before we get here. This
            # call is the idempotent backstop for any path that sets the file
            # during the insert itself — it no-ops when nothing is pending.
            await doc._snapshot_upload()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        # A new file was dropped on the intake field — snapshot it into a version.
        # (Guarded on a truthy value so our own `upload=None` clearing below and
        # ordinary metadata edits don't recurse.)
        if vals.get("upload"):
            for doc in records:
                await doc._snapshot_upload()
        return result

    # --- Lifecycle transitions (review → validate) ---------------------------
    async def action_submit_review(self):
        await self.update(status="In Review")

    async def action_validate(self):
        await self.update(status="Validated")

    async def action_reset_draft(self):
        await self.update(status="Draft")

    async def action_send_request(self):
        """Email the person a Requested document is waiting on a link to upload it.

        The link is a secret token, not a portal page: the person asked is often not a
        customer with an account (a new vendor's accountant), and the link opens exactly one
        upload slot — this document — and stops working once the file arrives. Sending again
        re-sends the same link."""
        if self.doc_type != "Requested":
            raise UserError(t("Only a requested document can be sent as a request."))
        await self.fetch_related("assigned_to", "requested_by")
        email = (self.request_email or "").strip() or (
            self.assigned_to.email if self.assigned_to else "")
        if not email:
            raise UserError(t("Fill in who the document is requested from before sending the request."))

        template = await get_model("EmailTemplate").filter(identifier="document_request_template").first()
        if not template:
            raise UserError(t("The Document Request email template is missing. Update the Documents app to restore it."))

        token = self.request_token or secrets.token_urlsafe(32)
        base_url = await get_base_url()
        env = env_ctx.get()
        rendered = await template.render_template(template, "Document", self.id, extra_context={
            "document_name": self.name,
            "requester_name": self.requested_by.name if self.requested_by else (
                env.user.name if env.user else ""),
            "recipient_name": self.assigned_to.name if self.assigned_to else "",
            "upload_url": f"{base_url}/documents/request/{token}",
        })
        await get_model("Message").queue_email(
            author=env.user, contact_emails=[email], subject=rendered["subject"],
            body=rendered["content"], layout="Branded", company=self.company_id,
            model="Document", document=self.id,
        )
        vals = {"request_token": token, "request_sent_date": utc_now()}
        if not self.requested_by and env.user:
            # Whoever sends the request is who the arrival is reported to.
            vals["requested_by"] = env.user.id
        await self.update(**vals)
        return {"type": "notify", "color": "green",
                "message": t("Request sent to {email}.", email=email)}

    async def upload_limit_bytes(cls, company_id) -> int:
        """The company's Max Upload Size in bytes, 0 meaning no limit — what an upload route
        checks against the request's declared size before reading the body."""
        limit_mb = await get_model("Configuration").get_config("documents_max_upload_mb", company_id)
        return limit_mb * 1024 * 1024 if limit_mb > 0 else 0

    async def _attach_uploaded_file(self, filename, content: bytes):
        """Drop a received file on the intake field, which snapshots it into a version (and
        enforces the size limit there, before anything is kept)."""
        att_id = await get_model("Attachment").create_from_file(
            base64.b64encode(content).decode(), filename,
            model="Document", record=self.id, field="upload", is_public=False,
        )
        await self.update(upload=att_id)

    async def portal_upload(cls, folder, filename, content: bytes, contact):
        """A file a portal contact uploaded into a folder shared with them. The caller has
        established that the folder is shared with this contact and accepts uploads
        (`DocumentFolder.accepts_portal_uploads`); this files it. The document belongs to the
        folder's company and owner — a portal user owns nothing in the back office."""
        filename = (filename or "").strip() or t("Uploaded file")
        document = (await cls.create(
            name=filename,
            folder=folder.id,
            company=folder.company_id,
            owner=folder.owner_id,
        ))[0]
        await document._attach_uploaded_file(filename, content)
        await get_model("Message").create(
            content=t("Uploaded from the portal by {name}.", name=contact.name),
            model="Document", document=document.id, message_type="Note",
        )
        return document

    async def receive_requested_file(self, filename, content: bytes):
        """The file a request link was sent for. Refused once the request is fulfilled."""
        if self.doc_type != "Requested":
            raise UserError(t("This request has already been fulfilled."))
        await self._attach_uploaded_file((filename or "").strip() or self.name, content)

    async def _close_request(self, version):
        """A requested file has arrived: the upload link stops working, the arrival is noted
        on the document, and whoever asked for it is told."""
        await self.fetch_related("requested_by")
        Message = get_model("Message")
        await Message.create(
            content=t("Requested file received: {file}.", file=version.file_name),
            model="Document", document=self.id, message_type="Note",
        )
        requester = self.requested_by
        template = await get_model("EmailTemplate").filter(
            identifier="document_request_fulfilled_template").first()
        if requester and requester.email and template:
            rendered = await template.render_template(template, "Document", self.id, extra_context={
                "document_name": self.name,
                "file_name": version.file_name,
                "document_url": f"{await get_base_url()}/app/documents_root_menu/document_action/{self.id}",
            })
            await Message.queue_email(
                author=None, contact_emails=[requester.email], subject=rendered["subject"],
                body=rendered["content"], layout="Branded", company=self.company_id,
                model="Document", document=self.id,
            )

    async def action_view_versions(self):
        """Open this document's version history as a list."""
        return await get_action(
            identifier="document_version_action",
            global_filter=f"Q(document={self.id})",
        )

    async def _apply_folder_default_tags(self):
        """Inherit the folder's default tags onto a new document."""
        if not self.folder_id:
            return
        Folder = get_model("DocumentFolder")
        folder = await Folder.filter(id=self.folder_id).prefetch_related("default_tags").first()
        if not folder or not folder.default_tags:
            return
        await self.update(tags=[["link", tag.id] for tag in folder.default_tags])

    async def _snapshot_upload(self):
        """Move the file sitting on the `upload` intake field into a fresh,
        version-owned DocumentVersion, then clear the intake column. Idempotent:
        no-ops when nothing is staged on `upload`.

        The version's Attachment is re-homed away from (Document, id, 'upload'),
        so a later upload replacing `upload` — whose delete keys on that exact
        (model, record, field) — can never reach a prior version's bytes."""
        Attachment = get_model("Attachment")
        DocumentVersion = get_model("DocumentVersion")

        att = await Attachment.filter(model="Document", record=self.id, field="upload").first()
        if not att:
            return
        # The company's Max Upload Size (0 = no limit). Raised before anything is written,
        # so a refused file leaves the document — and its history — exactly as it was.
        limit_mb = await get_model("Configuration").get_config(
            "documents_max_upload_mb", self.company_id)
        if limit_mb > 0 and att.file_size > limit_mb * 1024 * 1024:
            raise ValidationError(t(
                "{file} is larger than the {limit} MB an upload may be.",
                file=att.name, limit=limit_mb,
            ))

        was_requested = self.doc_type == "Requested"
        n = await DocumentVersion.filter(document=self.id).count() + 1
        note = "Initial version" if n == 1 else "New version"
        version = (await DocumentVersion.create(
            document=self.id,
            version_number=n,
            file=att.id,
            file_name=att.name,
            file_size=att.file_size,
            mimetype=att.mimetype,
            checksum=att.checksum,
            note=note,
        ))[0]

        # Re-home the attachment onto the version (the ownership move).
        await Attachment.update(
            [att], model="DocumentVersion", record=version.id, field="file"
        )
        # Render a PDF preview for Office files (no-op for PDFs/images).
        await version.generate_preview()
        # Clear the staging pointer and denormalize the current file's metadata.
        # `upload=None` never deletes an attachment (only "" does), and by now the
        # attachment no longer matches (Document, id, 'upload') anyway.
        await self.update(
            current_version=version.id,
            upload=None,
            doc_type="File",
            # A fulfilled request's link must not take a second file.
            request_token=None,
            file_name=att.name,
            file_size=att.file_size,
            mimetype=att.mimetype,
            # What the search's "Content" filter reads: the current version's text.
            content_index=await version.extract_text(),
        )
        if was_requested:
            await self._close_request(version)

    async def cron_archive_expired(cls):
        """Archive documents left untouched longer than their folder's retention period
        ("Auto-Archive After (days)"; 0 keeps them forever). Archived, never deleted: an
        archived document and its versions come back with the archive filter."""
        Folder = get_model("DocumentFolder")
        now = datetime.now(timezone.utc)
        for folder in await Folder.filter(retention_days__gt=0).all():
            cutoff = now - timedelta(days=folder.retention_days)
            stale = await cls.filter(folder=folder.id, updated_date__lt=cutoff).all()
            if stale:
                await cls.update(stale, active=False)
