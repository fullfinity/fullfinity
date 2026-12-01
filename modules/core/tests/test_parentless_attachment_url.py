# SPDX-License-Identifier: Apache-2.0
"""A file with no parent record is reachable only by whoever can reach it through something.

`/api/files/<id>/url` mints a signed URL — a bearer grant to the bytes. For a file hanging off a
record it re-resolves that record under the caller's own scope first; a file with NO parent
record (an inbound email's attachment, a file sent in a chat or a message, an email template's
attachment) was handed out to any internal user who named its id. Ids are sequential, so that
was every mail attachment the company had received, across companies and private channels.

Now a parentless file is reachable by the person who uploaded it, or through a message or an
email template that carries it — read, as everything else is, under the caller's own rules.
"""

from fastapi import HTTPException

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.routes.attachment import AttachmentController


class _Req:
    query_params = {}


class TestParentlessAttachmentUrl(TestCase):
    async def _file(self, name):
        with elevate():
            return (await get_model("Attachment").create(
                name=name, base64="aGVsbG8=", mimetype="text/plain"))[0]

    async def test_a_stranger_cannot_mint_a_url_for_a_parentless_file(self):
        secret = await self._file("payslip-march.pdf")
        async with self.act_as_role("core_internal", email="stranger.files@example.com"):
            with self.assertRaises(HTTPException) as ctx:
                await AttachmentController().get_attachment_url(_Req(), secret.id)
        self.assertEqual(ctx.exception.status_code, 401)

    async def test_a_file_on_a_message_the_caller_can_read_is_reachable(self):
        shared = await self._file("minutes.txt")
        with elevate():
            company = await get_model("Company").filter().order_by("id ASC").first()
            await get_model("Message").create(
                content="See attached", message_type="Message", model="Company", document=company.id,
                attachments=[["link", [shared.id]]])
        async with self.act_as_role("core_internal", email="reader.files@example.com"):
            result = await AttachmentController().get_attachment_url(_Req(), shared.id)
        self.assertIn(f"/filestore/view/{shared.id}", result["url"])

    async def test_the_uploader_reaches_their_own_parentless_file(self):
        user = await self.role_user("core_internal", email="uploader.files@example.com")
        own = await self._file("draft-upload.png")
        with elevate():
            await get_model("Attachment").filter(id=own.id).update(created_by=user.id)
        async with self.act_as_role("core_internal", email="uploader.files@example.com"):
            result = await AttachmentController().get_attachment_url(_Req(), own.id)
        self.assertIn(f"/filestore/view/{own.id}", result["url"])
