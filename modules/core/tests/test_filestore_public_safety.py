# SPDX-License-Identifier: Apache-2.0
"""The filestore route on a server that hosts several databases, and with files anyone uploaded.

* **A signed file URL names its database.** One server hosts several databases with ONE
  SECRET_KEY, and attachment ids are sequential in each. A signature over only
  `(attachment_id, expires)` was valid on every database: a URL minted by one tenant — any user
  there can mint one for a file they own — served the attachment with the same id from another
  tenant's host, private or not.
* **An uploaded page never runs on our origin.** Survey answers, live-chat files and portal
  uploads come from anonymous people; the type is guessed from the name they chose. An
  `evil.html` or `evil.svg` served inline from `/filestore/view/<id>` runs its script with the
  staff member's session the moment they open it. Scriptable types are always downloaded, and
  sandboxed if a browser renders them anyway.
"""

import base64

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.testing import TestCase


class _Request:
    headers: dict = {}
    cookies: dict = {}


def _controller():
    from fullfinity.modules.core.routes.attachment import AttachmentController

    return AttachmentController()


def _query(url):
    from urllib.parse import parse_qs, urlparse

    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


class TestSignedUrlIsBoundToItsDatabase(TestCase):
    async def test_a_url_minted_by_another_database_is_refused(self):
        from fullfinity.engine.utils import build_file_url
        from fullfinity.modules.core.routes.attachment import verify_signature

        env = env_ctx.get()
        own = env.db_name
        env.db_name = f"{own}_another_tenant"
        try:
            foreign = _query(build_file_url(41))
        finally:
            env.db_name = own
        self.assertFalse(verify_signature(41, int(foreign["expires"]), foreign["sig"]))
        # ...and this database's own URL for the same id still verifies.
        own_url = _query(build_file_url(41))
        self.assertTrue(verify_signature(41, int(own_url["expires"]), own_url["sig"]))


class TestUploadedActiveContentNeverRendersInline(TestCase):
    async def _upload(self, name, content: bytes):
        Attachment = get_model("Attachment")
        attachment_id = await Attachment.create_from_file(
            file_content=base64.b64encode(content).decode(), filename=name, is_public=True,
        )
        return await Attachment.filter(id=attachment_id).first()

    async def test_html_is_downloaded_and_sandboxed(self):
        att = await self._upload("evil.html", b"<script>alert(document.cookie)</script>")
        response = await _controller().get_attachment_file(_Request(), "view", att.id)
        self.assertTrue(response.headers["content-disposition"].startswith("attachment"))
        self.assertIn("sandbox", response.headers.get("content-security-policy", ""))

    async def test_svg_is_downloaded_and_sandboxed(self):
        att = await self._upload("logo.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>')
        response = await _controller().get_attachment_file(_Request(), "view", att.id)
        self.assertTrue(response.headers["content-disposition"].startswith("attachment"))
        self.assertIn("sandbox", response.headers.get("content-security-policy", ""))

    async def test_a_pdf_still_opens_inline(self):
        att = await self._upload("invoice.pdf", b"%PDF-1.4\n%%EOF\n")
        response = await _controller().get_attachment_file(_Request(), "view", att.id)
        self.assertTrue(response.headers["content-disposition"].startswith("inline"))
