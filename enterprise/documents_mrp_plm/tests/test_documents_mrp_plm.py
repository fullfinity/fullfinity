# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""documents_mrp_plm — engineering files are stored once, in the Documents hub.

The duplication this bridge exists to remove: without it, a drawing attached to a
BOM lives on EngineeringDocument.file with its own revision chain while the same
drawing filed in Documents lives on a Document with its own version chain — two
copies of the bytes, two histories, and searchable in one app but not the other.

Run with:
    ./fullfinity-server -c config.yaml test --module documents_mrp_plm
"""

import base64

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# A tiny real file so the attachment/version path is exercised for real, not mocked.
SAMPLE = base64.b64encode(b"%PDF-1.4 engineering drawing").decode()


class TestDocumentsMrpPlm(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Currency = get_model("Currency")

        self.ED = get_model("EngineeringDocument")
        self.Document = get_model("Document")
        self.DocumentVersion = get_model("DocumentVersion")
        self.Attachment = get_model("Attachment")

        self.currency = await Currency.filter(name="USD").first()
        if not self.currency:
            self.currency = await Currency.create(name="USD", symbol="$", rounding=0.01)
        self.company = await Company.create(name="PLM Docs Co", currency=self.currency)

    async def _upload(self, record, filename="drawing.pdf"):
        """Attach a file to an EngineeringDocument the way the form's FileInput does."""
        att_id = await self.Attachment.create_from_file(
            SAMPLE, filename,
            model="EngineeringDocument", record=record.id, field="file", is_public=False,
        )
        await record.update(file=att_id)
        return att_id

    async def test_upload_is_filed_into_the_hub(self):
        doc = (await self.ED.create(
            name="Frame Assembly Drawing", document_type="Drawing", company=self.company,
        ))[0]
        att_id = await self._upload(doc)

        doc = await self.ED.filter(id=doc.id).first()
        self.assertIsNotNone(doc.document_id, "the file should have been filed into Documents")

        # The hub owns the bytes: one Document, one version, holding that attachment.
        hub = await self.Document.filter(id=doc.document_id).first()
        self.assertEqual(hub.res_model, "EngineeringDocument")
        self.assertEqual(hub.res_id, doc.id)
        versions = await self.DocumentVersion.filter(document=hub.id).all()
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0].file, att_id)

        # And the engineering record no longer holds a second pointer to it — the
        # whole point is that the file is not in two places.
        self.assertFalse(doc.file)

        # The bytes were re-homed, not copied or destroyed.
        att = await self.Attachment.filter(id=att_id).first()
        self.assertIsNotNone(att)
        self.assertEqual(att.model, "DocumentVersion")

    async def test_it_lands_in_the_engineering_folder(self):
        doc = (await self.ED.create(name="Spec", document_type="Specification",
                                    company=self.company))[0]
        await self._upload(doc, "spec.pdf")

        doc = await self.ED.filter(id=doc.id).first()
        hub = await self.Document.filter(id=doc.document_id).prefetch_related("folder").first()
        self.assertIsNotNone(hub.folder, "a fresh install must resolve the data/ folder")
        self.assertEqual(hub.folder.name, "Engineering")

    async def test_successive_revisions_are_versions_of_one_document(self):
        """The payoff for filing into the hub at all: revision 2 of a drawing is a new
        version of the same Document, not a second file with the same name."""
        v1 = (await self.ED.create(name="Layout", document_type="Drawing",
                                   revision_state="Active", company=self.company))[0]
        await self._upload(v1, "layout-r1.pdf")
        v1 = await self.ED.filter(id=v1.id).first()

        v2 = (await self.ED.create(name="Layout", document_type="Drawing",
                                   revision_state="Draft", version=2,
                                   previous_version=v1, company=self.company))[0]
        await self._upload(v2, "layout-r2.pdf")
        v2 = await self.ED.filter(id=v2.id).first()

        self.assertEqual(v2.document_id, v1.document_id, "both revisions file into one Document")
        versions = await self.DocumentVersion.filter(document=v2.document_id).all()
        self.assertEqual(len(versions), 2, "one chain of two versions, not two documents")

        # The hub points at the newest.
        hub = await self.Document.filter(id=v2.document_id).first()
        newest = max(versions, key=lambda v: v.version_number)
        self.assertEqual(hub.current_version_id, newest.id)

    async def test_release_validates_the_hub_document(self):
        doc = (await self.ED.create(name="Work Instruction", document_type="Work Instruction",
                                    revision_state="Draft", company=self.company))[0]
        await self._upload(doc, "wi.pdf")
        doc = await self.ED.filter(id=doc.id).first()

        hub = await self.Document.filter(id=doc.document_id).first()
        self.assertEqual(hub.status, "Draft", "an unreleased drawing must not read as approved")

        await doc.action_release()

        hub = await self.Document.filter(id=doc.document_id).first()
        self.assertEqual(hub.status, "Validated")

    async def test_superseded_stays_validated(self):
        """A superseded drawing was still genuinely approved — dropping it back to
        Draft in the hub would misrepresent it."""
        doc = (await self.ED.create(name="Old Spec", document_type="Specification",
                                    revision_state="Draft", company=self.company))[0]
        await self._upload(doc, "old-spec.pdf")
        doc = await self.ED.filter(id=doc.id).first()
        await doc.action_release()

        await doc.update(revision_state="Superseded")

        doc = await self.ED.filter(id=doc.id).first()
        hub = await self.Document.filter(id=doc.document_id).first()
        self.assertEqual(hub.status, "Validated")

    async def test_metadata_only_document_files_nothing(self):
        """An engineering document with no file yet is legitimate — a placeholder for
        a drawing still being produced. It must not manufacture an empty hub record."""
        doc = (await self.ED.create(name="Pending Drawing", document_type="Drawing",
                                    company=self.company))[0]
        doc = await self.ED.filter(id=doc.id).first()
        self.assertIsNone(doc.document_id)
