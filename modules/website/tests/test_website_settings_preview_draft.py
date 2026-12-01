# SPDX-License-Identifier: Apache-2.0
"""A builder panel that edits a WEBSITE FIELD must move the preview.

The page builder's Website tab holds the brand panel and every panel an app DECLARES
(`pageBuilderPanel`) — the blog's display switches, and whatever a third party adds next.
All of them edit fields on `Website`, and all of them draft their change and reload the
preview against it.

The preview used to apply a draft only where a branch had been written for its key
(`_theme`, `_brand`, `_header`, `_footer`, per-section settings). An app-declared field
had no branch and could never have one — we do not ship the app. So turning the blog's
"Comments" switch off changed the panel and left the preview showing comments, and every
future declared setting was born broken the same way.

The fix overlays the draft onto the Website RECORD, once, where the record is resolved.
Every consumer already reads `website.<field>`, so what these tests pin is that a field
nobody here has heard of previews with no rendering code at all — and that the overlay
stays in memory.

Run: ./fullfinity-server -c config.yaml test --module website -k website_settings_preview_draft
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Req:
    def __init__(self, **params):
        self.query_params = params
        self.headers = {}


class TestWebsiteFieldDraftReachesTheRender(TestCase):
    def _controller(self):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        controller = WebControllerWebsite()

        # The draft overlay is granted to whoever edits the site (a visitor's request is
        # pinned in test_preview_state_loaded_early); these tests are about what it does.
        async def _groups():
            return ["website_admin"]

        controller._group_names = _groups
        return controller

    async def _website(self):
        Website = get_model("Website")
        site = await Website.filter(is_default__eq=True).first()
        if not site:
            site = await Website.filter().first()
        if not site:
            self.skipTest("no website is installed")
        return site

    async def test_a_drafted_website_field_is_what_the_page_renders_from(self):
        """`_website` is the app panels' draft key — the one nothing used to read."""
        controller = self._controller()
        site = await self._website()
        saved = site.name

        controller._draft_settings = {"_website": {"name": "Drafted Site Name"}}
        drafted = await controller._apply_website_draft(site)

        self.assertEqual(
            drafted.name,
            "Drafted Site Name",
            "a draft on a Website field did not reach the record the page renders from, "
            "so the panel and the preview disagree",
        )
        self.assertNotEqual(saved, "Drafted Site Name", "fixture already carried the drafted value")

    async def test_brand_travels_the_same_path_as_an_app_panel(self):
        """Two panels, two keys, one mechanism — brand is not special-cased any more."""
        controller = self._controller()
        site = await self._website()

        controller._draft_settings = {"_brand": {"name": "Brand Draft"}}

        self.assertEqual((await controller._apply_website_draft(site)).name, "Brand Draft")

    async def test_a_draft_key_that_is_not_a_field_is_ignored(self):
        """The builder's own bookkeeping (`_newSections`, ids) rides in the same dict."""
        controller = self._controller()
        site = await self._website()

        controller._draft_settings = {"_website": {"not_a_website_field": "x"}}

        await controller._apply_website_draft(site)  # must not raise

    async def test_the_overlay_never_reaches_the_database(self):
        """It is a rendering overlay. A drafted value that persisted would publish an edit
        the user never saved — and to every visitor, not just the one previewing."""
        controller = self._controller()
        site = await self._website()
        saved = site.name

        controller._draft_settings = {"_website": {"name": "Never Saved"}}
        await controller._apply_website_draft(site)
        await get_model("Website").flush()

        fresh = await get_model("Website").filter(id__eq=site.id).bypass_cache().first()
        self.assertEqual(
            fresh.name,
            saved,
            "the preview overlay was written to the database — an unsaved draft became the "
            "live site",
        )

    async def test_a_request_without_a_draft_renders_what_is_saved(self):
        controller = self._controller()
        site = await self._website()
        saved = site.name

        controller._draft_settings = None

        self.assertEqual((await controller._apply_website_draft(site)).name, saved)

    async def test_the_resolver_applies_the_draft_for_every_route(self):
        """Routes reach a website through `_get_website_for_request` — the blog reads its
        display switches off it before it builds a render context — so the overlay has to
        happen there, not in the chrome."""
        controller = self._controller()
        site = await self._website()
        Website = get_model("Website")

        try:
            stored = await Website.store_preview_draft({"_website": {"name": "Via Resolver"}})
        except Exception:
            self.skipTest("cache backend not available")
        token = (stored or {}).get("token")
        if not token:
            self.skipTest("cache backend not available")

        resolved = await controller._get_website_for_request(
            _Req(preview="1", preview_token=token, website=site.identifier)
        )

        self.assertIsNotNone(resolved, "the resolver found no website to render")
        self.assertEqual(
            resolved.name,
            "Via Resolver",
            "the resolver returned the saved record, so a route reading a setting off it "
            "(the blog does) previews the saved value",
        )
