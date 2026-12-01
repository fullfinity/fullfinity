# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Uploading is intake-then-snapshot, and no upload may ever destroy history.

The bug class these tests exist to catch is silent byte loss. `Document.upload`
is a `File` field, and a File field's replace deletes the attachment keyed on
(model, record, field) — so if a version's attachment were left sitting on
(Document, id, 'upload'), the *second* upload would delete the *first*
version's bytes while leaving the DocumentVersion row behind. The history would
look intact in the list and 404 on download.

`_snapshot_upload` avoids that by re-homing each attachment onto its version
before clearing the intake column. These tests assert the re-homing, and assert
it from the outside: after N uploads there are N versions and N retrievable
attachments.

Run with:
    ./fullfinity-server -c config.yaml test --module documents -k test_document_versions
"""

import base64

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

PDF = base64.b64encode(b"%PDF-1.4 contract v1").decode()
PDF_V2 = base64.b64encode(b"%PDF-1.4 contract v2 revised").decode()
PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n fake image bytes").decode()


class DocumentTestBase(TestCase):
    async def setUp(self):
        self.Document = get_model("Document")
        self.DocumentVersion = get_model("DocumentVersion")
        self.DocumentFolder = get_model("DocumentFolder")
        self.DocumentTag = get_model("DocumentTag")
        self.Attachment = get_model("Attachment")

    async def _upload(self, doc, payload=PDF, filename="contract.pdf"):
        """Drop a file on the intake field exactly as the form's upload widget does:
        create the attachment against (Document, id, 'upload'), then write the id
        to `upload`. The update override snapshots it into a version."""
        att_id = await self.Attachment.create_from_file(
            payload, filename,
            model="Document", record=doc.id, field="upload", is_public=False,
        )
        await doc.update(upload=att_id)
        return att_id

    async def _reload(self, doc):
        return await self.Document.filter(id=doc.id).first()


class TestUploadSnapshot(DocumentTestBase):
    async def test_upload_becomes_a_version_and_intake_is_cleared(self):
        """One upload -> one version, and `upload` is never the durable home."""
        doc = (await self.Document.create(name="Supply Contract"))[0]
        att_id = await self._upload(doc)

        doc = await self._reload(doc)
        versions = await self.DocumentVersion.filter(document=doc.id).all()
        self.assertEqual(len(versions), 1, "the upload should have produced one version")
        self.assertEqual(versions[0].version_number, 1)
        self.assertEqual(versions[0].file, att_id, "the version owns the uploaded attachment")
        self.assertEqual(versions[0].note, "Initial version")

        self.assertEqual(doc.current_version_id, versions[0].id)
        self.assertFalse(doc.upload, "the intake column must be cleared after snapshotting")

    async def test_attachment_is_rehomed_onto_the_version(self):
        """The ownership move is what protects history from the next upload's
        File-field replace, which keys on (model, record, field)."""
        doc = (await self.Document.create(name="Rehome Check"))[0]
        att_id = await self._upload(doc)

        att = await self.Attachment.filter(id=att_id).first()
        self.assertIsNotNone(att, "the attachment must survive the snapshot")
        self.assertEqual(att.model, "DocumentVersion")
        self.assertEqual(att.field, "file")
        version = await self.DocumentVersion.filter(document=doc.id).first()
        self.assertEqual(att.record, version.id)

    async def test_metadata_is_denormalized_onto_the_document(self):
        """List/search render off the Document row, not a join to the version."""
        doc = (await self.Document.create(name="Metadata Check"))[0]
        await self._upload(doc, filename="signed-contract.pdf")

        doc = await self._reload(doc)
        self.assertEqual(doc.file_name, "signed-contract.pdf")
        self.assertEqual(doc.mimetype, "application/pdf")
        self.assertGreater(doc.file_size, 0)
        self.assertEqual(doc.doc_type, "File", "an uploaded document is a File, not a Link")

    async def test_second_upload_does_not_destroy_the_first_version(self):
        """The regression this module's design exists to prevent: replacing the
        file must add a version, never garbage-collect the previous one's bytes."""
        doc = (await self.Document.create(name="Versioned Contract"))[0]
        first_att = await self._upload(doc, PDF, "contract-v1.pdf")
        second_att = await self._upload(doc, PDF_V2, "contract-v2.pdf")

        self.assertNotEqual(first_att, second_att)

        versions = await self.DocumentVersion.filter(document=doc.id).order_by(
            "version_number ASC"
        ).all()
        self.assertEqual([v.version_number for v in versions], [1, 2])
        self.assertEqual([v.file for v in versions], [first_att, second_att])
        self.assertEqual(versions[1].note, "New version")

        # Both sets of bytes are still retrievable — this is the assertion that
        # fails if the intake attachment is ever left on (Document, id, 'upload').
        for att_id in (first_att, second_att):
            att = await self.Attachment.filter(id=att_id).first()
            self.assertIsNotNone(att, f"attachment {att_id} was destroyed by a later upload")

        doc = await self._reload(doc)
        self.assertEqual(doc.current_version_id, versions[1].id, "current is the newest")
        self.assertEqual(doc.file_name, "contract-v2.pdf")

    async def test_many_uploads_keep_every_version(self):
        """Version numbering stays dense and monotonic across repeated replaces."""
        doc = (await self.Document.create(name="Frequently Revised"))[0]
        att_ids = [await self._upload(doc, PDF, f"rev-{n}.pdf") for n in range(1, 5)]

        versions = await self.DocumentVersion.filter(document=doc.id).order_by(
            "version_number ASC"
        ).all()
        self.assertEqual([v.version_number for v in versions], [1, 2, 3, 4])
        self.assertEqual([v.file for v in versions], att_ids)

        surviving = await self.Attachment.filter(id__in=att_ids).count()
        self.assertEqual(surviving, 4, "every version's bytes must still exist")

    async def test_metadata_edit_does_not_create_a_spurious_version(self):
        """The snapshot is guarded on a truthy `upload`; ordinary edits must not
        recurse into it."""
        doc = (await self.Document.create(name="Rename Me"))[0]
        await self._upload(doc)
        await doc.update(name="Renamed")

        count = await self.DocumentVersion.filter(document=doc.id).count()
        self.assertEqual(count, 1, "renaming a document is not a new version")


class TestComputedFileFields(DocumentTestBase):
    async def test_version_count_tracks_uploads(self):
        doc = (await self.Document.create(name="Counted"))[0]
        doc = await self._reload(doc)
        self.assertEqual(doc.version_count, 0)

        await self._upload(doc)
        self.assertEqual((await self._reload(doc)).version_count, 1)

        await self._upload(doc, PDF_V2, "second.pdf")
        self.assertEqual((await self._reload(doc)).version_count, 2)

    async def test_file_points_at_the_current_version(self):
        """`file` is computed and non-stored precisely so reading it can never
        trigger a File-field replace against version history."""
        doc = (await self.Document.create(name="Pointer"))[0]
        await self._upload(doc, PDF, "v1.pdf")
        second = await self._upload(doc, PDF_V2, "v2.pdf")

        doc = await self._reload(doc)
        self.assertEqual(doc.file, second)

    async def test_image_preview_dispatch(self):
        doc = (await self.Document.create(name="Logo"))[0]
        await self._upload(doc, PNG, "logo.png")

        doc = await self._reload(doc)
        self.assertTrue(doc.is_image)
        self.assertFalse(doc.is_previewable_pdf)

    async def test_pdf_previews_itself(self):
        doc = (await self.Document.create(name="Report"))[0]
        await self._upload(doc, PDF, "report.pdf")

        doc = await self._reload(doc)
        self.assertFalse(doc.is_image)
        self.assertTrue(doc.is_previewable_pdf)
        self.assertEqual(doc.preview_pdf, doc.file, "a PDF is previewed directly")

    async def test_a_page_of_documents_says_which_preview_as_pdf(self):
        """The document browser reads `is_previewable_pdf` for a whole page of documents to
        decide which offer Preview, so the compute must answer per row on a recordset."""
        pdf = (await self.Document.create(name="Page Report"))[0]
        await self._upload(pdf, PDF, "page-report.pdf")
        png = (await self.Document.create(name="Page Logo"))[0]
        await self._upload(png, PNG, "page-logo.png")

        page = await self.Document.filter(id__in=[pdf.id, png.id]).order_by("id ASC").all()
        self.assertEqual([d.is_previewable_pdf for d in page], [True, False])

    async def test_document_with_no_file_has_no_preview(self):
        """A `Requested` placeholder has no version; the preview computes must
        not raise on it."""
        doc = (await self.Document.create(name="Awaiting Upload", doc_type="Requested"))[0]
        doc = await self._reload(doc)
        self.assertFalse(doc.is_image)
        self.assertFalse(doc.is_previewable_pdf)
        self.assertFalse(doc.preview_pdf)
        self.assertFalse(doc.file)
