# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""What the Documents settings promise, they do.

Three of them were shown and read by nothing: "Max Upload Size (MB)" let any size through,
a folder's "Auto-Archive After (days)" never archived anything (the retention job it named
did not exist), and the search's "Content" filter searched a column nothing ever filled.

Run with:
    ./fullfinity-server -c config.yaml test --module documents -k test_document_settings
"""
import base64
from datetime import datetime, timedelta, timezone

import fitz

from fullfinity.engine.base import ValidationError, as_company, get_model, get_user_company
from fullfinity.engine.testing import TestCase


def _pdf(text):
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), text, fontsize=11, fontname="helv")
    return base64.b64encode(doc.tobytes()).decode()


class DocumentSettingsTest(TestCase):
    async def setUp(self):
        self.Document = get_model("Document")
        self.Attachment = get_model("Attachment")
        company = await get_user_company(self.env.user) if self.env.user else None
        self.company = company or await get_model("Company").filter().first()

    async def _upload(self, doc, payload, filename):
        att_id = await self.Attachment.create_from_file(
            payload, filename, model="Document", record=doc.id, field="upload", is_public=False)
        await doc.update(upload=att_id)

    async def _max_upload(self, mb):
        with as_company(self.company.id):
            conf = await get_model("Configuration").new({"documents_max_upload_mb": mb})
            await conf.action_save()

    async def test_upload_over_the_limit_is_refused(self):
        await self._max_upload(1)
        doc = (await self.Document.create(name="Big", company=self.company.id))[0]
        big = base64.b64encode(b"x" * (1024 * 1024 + 1)).decode()
        with self.assertRaises(ValidationError):
            await self._upload(doc, big, "big.bin")

    async def test_upload_within_the_limit_or_unlimited_is_kept(self):
        await self._max_upload(1)
        doc = (await self.Document.create(name="Small", company=self.company.id))[0]
        await self._upload(doc, base64.b64encode(b"y" * 1000).decode(), "small.bin")
        self.assertEqual(await get_model("DocumentVersion").filter(document=doc.id).count(), 1)

        await self._max_upload(0)
        doc2 = (await self.Document.create(name="Any", company=self.company.id))[0]
        await self._upload(doc2, base64.b64encode(b"z" * (1024 * 1024 + 1)).decode(), "any.bin")
        self.assertEqual(await get_model("DocumentVersion").filter(document=doc2.id).count(), 1)

    async def test_pdf_text_is_searchable_by_content(self):
        doc = (await self.Document.create(name="Lease", company=self.company.id))[0]
        await self._upload(doc, _pdf("Quarterly rent is payable in advance"), "lease.pdf")
        found = await self.Document.filter(content_index__icontains="payable in advance").all()
        self.assertIn(doc.id, [d.id for d in found])

    async def test_folder_retention_archives_untouched_documents(self):
        Folder = get_model("DocumentFolder")
        folder = (await Folder.create(name="Short Retention", retention_days=30))[0]
        keep_folder = (await Folder.create(name="Keep Forever"))[0]
        old = (await self.Document.create(name="Old", folder=folder.id))[0]
        fresh = (await self.Document.create(name="Fresh", folder=folder.id))[0]
        forever = (await self.Document.create(name="Forever", folder=keep_folder.id))[0]
        long_ago = (datetime.now(timezone.utc) - timedelta(days=45)).replace(tzinfo=None)
        # Backdate "last touched" the way time would — raw, since every ORM write stamps now.
        from fullfinity.engine.models import Model
        await Model.flush()
        await self.env.conn.execute(
            "UPDATE document SET updated_date = $1 WHERE id = ANY($2::int[])",
            long_ago, [old.id, forever.id])

        await self.Document.cron_archive_expired()

        active = {d.id for d in await self.Document.filter(id__in=[old.id, fresh.id, forever.id]).all()}
        self.assertNotIn(old.id, active, "a document past its folder's retention is archived")
        self.assertIn(fresh.id, active, "a recently touched document stays")
        self.assertIn(forever.id, active, "a folder with no retention keeps everything")
