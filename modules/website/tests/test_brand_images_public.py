# SPDX-License-Identifier: Apache-2.0
"""A website's Logo, Dark Mode Logo and Favicon are served to visitors with no session.

They were stored private, and the filestore route serves a private file only to someone who
can read its record: the home page hid it by opening a visitor session first, while the 404
page drew a broken logo and crawlers and link previews were refused it on every page. The
`/favicon.ico` route had its own copy of the problem — it read the attachment row as the
anonymous visitor, who may read none, and silently served the default icon instead.

`migrations.make_site_brand_images_public` (ledger `data` id=13) makes the images chosen
before the fix public; this file is that entry's fixture.

Run: ./fullfinity-server -c config.yaml test --module website -k test_brand_images_public
"""
import base64

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.website.migrations import make_site_brand_images_public

PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
)
PNG = base64.b64encode(PNG_BYTES).decode()


class _Request:
    """A request with no session: a crawler, a link preview, a first visit."""
    headers: dict = {}
    cookies: dict = {}


class TestBrandImagesPublic(TestCase):
    async def setUp(self):
        self.website = await get_model("Website").filter().first()
        self.assertIsNotNone(self.website, "the website module ships a website")

    async def _reread(self):
        return await get_model("Website").filter(id=self.website.id).first()

    async def test_logo_is_served_without_a_session(self):
        from fullfinity.modules.core.routes.attachment import AttachmentController

        await self.website.update(
            logo=f"logo.png;image/png;base64,{PNG}",
            logo_dark=f"logo-dark.png;image/png;base64,{PNG}",
        )
        website = await self._reread()
        for attachment_id in (website.logo, website.logo_dark):
            attachment = await get_model("Attachment").filter(id=attachment_id).first()
            self.assertTrue(attachment.is_public)
            # Raises a 401 for a private file asked for with no session.
            await AttachmentController().get_attachment_file(_Request(), "view", attachment_id)

    async def test_favicon_route_serves_the_uploaded_favicon_to_a_visitor(self):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        await self.website.update(favicon=f"favicon.png;image/png;base64,{PNG}")
        website = await self._reread()
        controller = WebControllerWebsite()

        async def resolve(request):
            return website

        controller._get_website_for_request = resolve
        # A PUBLIC account only. `act_as_role("core_public")` alone would LINK the group onto a
        # new user, who starts Internal — and an internal user may read the row, so the test
        # would pass against the bug it pins.
        email = "anonymous_visitor@test.fullfinity"
        visitor = await self.role_user("core_public", email=email)
        public = await get_model("Group").filter(identifier__eq="core_public").first()
        await visitor.update(groups=[["set", [public.id]]])
        async with self.act_as_role("core_public", email=email):
            response = await controller.favicon(_Request())
        from fastapi.responses import FileResponse

        self.assertFalse(isinstance(response, FileResponse), "the default favicon was served instead")
        self.assertEqual(response.body, PNG_BYTES)

    async def test_migration_makes_existing_brand_images_public(self):
        """Images a website points at become public — including a Media Library pick, which
        belongs to no record — while any other private file is left alone; a second run
        changes nothing."""
        Attachment = get_model("Attachment")
        logo = await Attachment.create_from_file(PNG, "old-logo.png", is_public=False)
        logo_dark = await Attachment.create_from_file(PNG, "old-dark.png", is_public=False)
        favicon = await Attachment.create_from_file(PNG, "old-favicon.png", is_public=False)
        unrelated = await Attachment.create_from_file(PNG, "payslip.png", is_public=False)
        await self.website.update(logo={"id": logo}, logo_dark={"id": logo_dark}, favicon={"id": favicon})
        await get_model("Website").flush()

        await make_site_brand_images_public(self.env)
        await make_site_brand_images_public(self.env)  # idempotent

        rows = {r["id"]: r["is_public"] for r in await self.env.conn.fetch(
            "SELECT id, is_public FROM attachment WHERE id = ANY($1::int[])",
            [logo, logo_dark, favicon, unrelated])}
        self.assertTrue(rows[logo])
        self.assertTrue(rows[logo_dark])
        self.assertTrue(rows[favicon])
        self.assertFalse(rows[unrelated], "an unrelated private attachment was made public")
