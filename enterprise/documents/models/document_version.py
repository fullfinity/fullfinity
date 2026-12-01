# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class DocumentVersion(Model):
    """An immutable snapshot of a document's file. Each upload creates a new
    version and re-points `Document.current_version` at it; prior versions keep
    their own retained Attachment, so the bytes survive every replace.

    The `file` attachment is owned by the version (the Document's `upload` intake
    field is re-homed onto it), never shared with a live field that could be
    replaced — that is what keeps version history from being garbage-collected."""

    _verbose_name = "Document Version"
    _name_field = "file_name"
    _order_by = ["version_number DESC"]

    document = ManyToOne(
        "Document",
        related_name="versions",
        required=True,
        on_delete="CASCADE",
        description="Document",
    )
    version_number = Integer(default=1, description="Version")
    file = File(description="File")
    # A PDF rendering of `file` for inline preview when the source isn't natively
    # previewable (Office docs → LibreOffice → PDF). Null for PDFs (preview the
    # file directly) and images. Generated once, on upload.
    preview_attachment = File(description="Preview PDF")
    file_name = Char(max_length=255, description="File Name")
    file_size = Integer(default=0, description="Size")
    mimetype = Char(max_length=255, description="Type")
    checksum = Char(max_length=64, description="Checksum")
    author = ManyToOne(
        "User",
        related_name="authored_document_versions",
        on_delete="SET NULL",
        description="Uploaded By",
        default=lambda self: (env_ctx.get().user.id if env_ctx.get().user else None),
        filter="Q(groups__identifier='core_internal')",
    )
    note = Char(max_length=255, description="Version Note")

    async def extract_text(self):
        """The version's text, for full-text search: a PDF's (or an Office file's rendered
        PDF preview's) text layer, or a plain-text file's contents. Empty for anything
        else — an image or a scanned PDF has no text to find."""
        from ._office import extract_text

        Attachment = get_model("Attachment")
        for att_id in (self.file, self.preview_attachment):
            if not att_id:
                continue
            att = await Attachment.filter(id=att_id).first()
            content = await attachment_bytes(att) if att else None
            text = extract_text(content, att.mimetype if att else None) if content else ""
            if text:
                return text
        return None

    async def generate_preview(self):
        """Render an Office source file to a cached PDF for inline preview. No-op
        for PDFs/images (previewed directly) or when LibreOffice can't convert it."""
        from ._office import is_office, office_to_pdf

        if not self.file or not is_office(self.file_name):
            return
        Attachment = get_model("Attachment")
        att = await Attachment.filter(id=self.file).first()
        content = await attachment_bytes(att) if att else None
        if content is None:
            return
        pdf = office_to_pdf(content, self.file_name)
        if not pdf:
            return
        import base64

        pid = await Attachment.create_from_file(
            base64.b64encode(pdf).decode(),
            (self.file_name.rsplit(".", 1)[0] + ".pdf"),
            model="DocumentVersion",
            record=self.id,
            field="preview_attachment",
            is_public=False,
        )
        await self.update(preview_attachment=pid)
