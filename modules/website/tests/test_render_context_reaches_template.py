# SPDX-License-Identifier: Apache-2.0
"""A value the render context carries must reach the page's HTML.

Reported from production: a site's Google Analytics ID was saved on the Website form, and
Google's Tag Assistant found no tag on the live site. `_build_render_context` set
`google_analytics_id` correctly, but `_render_page` handed the base template a hand-written
list of named values, and that one was never on the list. The template's `{% if
google_analytics_id %}` saw nothing and drew nothing. Nothing raised. `hreflang_links` (a
page's language alternates for search engines) was dropped the same way.

The renderer now passes the whole context, with its named values layered on top, so a value
set in the context no longer needs a second entry in a list to reach the page.

Run: ./fullfinity-server -c config.yaml test --module website -k render_context_reaches
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.website.tests.test_unbuilt_homepage_is_not_an_error import _Req


class TestTheRenderContextReachesTheTemplate(TestCase):

    def _controller(self):
        from fullfinity.modules.core.routes.web import WebController
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        class _ComposedWeb(WebControllerWebsite, WebController):
            pass

        return _ComposedWeb()

    async def _render(self, mutate_context=None):
        website = (await get_model("Website").create(
            name="Analytics Site", code="analytics-site", domain="", active=True,
            google_analytics_id="G-PINNED0001",
        ))[0]
        home = await get_model("WebPage").filter(website__id__eq=website.id, slug__eq="").first()
        self.assertIsNotNone(home, "a new website is provisioned with a home page")

        controller = self._controller()

        async def _site(_request):
            return await get_model("Website").filter(id=website.id).first()

        controller._get_website_for_request = _site
        request = _Req("/")
        controller._current_request = request
        await controller._load_preview_state(request)
        request_context = await controller._get_request_context(request, "")
        page = await get_model("WebPage").filter(id=home.id).prefetch_related("website").first()
        context = await controller._build_render_context(page, [], request_context)
        if mutate_context:
            mutate_context(context)
        return await controller._render_page(page, ["<p>body</p>"], context)

    async def test_the_google_analytics_tag_is_on_the_page(self):
        html = await self._render()

        self.assertIn(
            "googletagmanager.com/gtag/js?id=G-PINNED0001",
            html,
            "the site's Google Analytics ID was saved but no tag reached the page — the "
            "renderer dropped a value the render context carried",
        )

    async def test_hreflang_alternates_are_on_the_page(self):
        def _two_languages(context):
            context["hreflang_links"] = [
                {"code": "en", "url": "https://example.test/?lang=en"},
                {"code": "fr", "url": "https://example.test/?lang=fr"},
            ]

        html = await self._render(_two_languages)

        self.assertIn(
            '<link rel="alternate" hreflang="fr" href="https://example.test/?lang=fr">',
            html,
            "a page's language alternates were built and never drawn",
        )
