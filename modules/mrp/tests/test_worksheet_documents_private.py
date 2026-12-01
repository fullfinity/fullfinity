# SPDX-License-Identifier: Apache-2.0
"""Worksheet documents (engineering drawings, spec sheets) are private.

They were declared `File(public=True)` on routing operations and work orders, and the
filestore route serves a public attachment to anyone who names its sequential id — so every
drawing was one enumeration away, signed in or not. The fields are private now (pinned for
every model by core's `test_public_file_allowlist`), the Shop Floor kiosk hands the operator a
signed URL, and `migrations.make_worksheet_documents_private` (ledger `data` id=9) flips the
rows written before the fix — this file is that entry's fixture.

Run: ./fullfinity-server -c config.yaml test --module mrp -k test_worksheet_documents_private
"""
import base64

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.mrp.migrations import make_worksheet_documents_private


class TestWorksheetDocumentsPrivate(TestCase):
    async def test_migration_makes_existing_rows_private(self):
        """Worksheet documents written public become private; any other public attachment
        is left alone, and a second run changes nothing."""
        Attachment = get_model("Attachment")
        b64 = base64.b64encode(b"%PDF-1.4 drawing").decode()
        on_operation = await Attachment.create_from_file(
            b64, "op.pdf", model="BomOperation", record=999999201,
            field="worksheet_document", is_public=True)
        on_work_order = await Attachment.create_from_file(
            b64, "wo.pdf", model="WorkOrder", record=999999202,
            field="worksheet_document", is_public=True)
        product_photo = await Attachment.create_from_file(
            b64, "photo.png", model="Product", record=999999203, field="image", is_public=True)

        await make_worksheet_documents_private(self.env)
        await make_worksheet_documents_private(self.env)  # idempotent

        rows = {r["id"]: r["is_public"] for r in await self.env.conn.fetch(
            "SELECT id, is_public FROM attachment WHERE id = ANY($1::int[])",
            [on_operation, on_work_order, product_photo])}
        self.assertFalse(rows[on_operation])
        self.assertFalse(rows[on_work_order])
        self.assertTrue(rows[product_photo], "an unrelated public attachment was changed")
