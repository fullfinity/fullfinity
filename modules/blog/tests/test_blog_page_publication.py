# SPDX-License-Identifier: Apache-2.0
"""Unpublishing the blog page has to take it down.

Reported: the blog index was unpublished in the builder and still served `/blog` to an
incognito visitor. It is a route-backed page — the blog app renders it, but it HAS an
editable page behind it, and that page's Published switch is what the author is operating.
Only the website's catch-all consulted the flag, so for `/blog` (and the shop, and the cart)
"unpublish" changed the builder and nothing else.

Lives in blog because a route-backed page only exists where a module declares one: with the
blog uninstalled there is no `/blog` to take down, and the test would pass vacuously.

Run: ./fullfinity-server -c config.yaml test --module blog -k blog_page_publication
"""

from fastapi import HTTPException

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Req:
    def __init__(self, path, **params):
        self.query_params = params
        self.headers = {}
        self.url = type("_Url", (), {"path": path})()


class TestBlogPagePublication(TestCase):
    def _controller(self, groups=("core_portal",)):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        controller = WebControllerWebsite()

        async def _groups():
            return list(groups)

        # The visitor and the editor are told apart by group, and every user the harness
        # mints lands in the same one — so the caller is stated here, which is exactly the
        # input the decision reads.
        controller._group_names = _groups
        return controller

    async def _blog_page(self):
        site = await get_model("Website").filter().first()
        if not site:
            self.skipTest("no website is installed")
        return site, await site.get_template_page("blog")

    async def test_the_public_cannot_reach_an_unpublished_blog_page(self):
        site, page = await self._blog_page()
        await page.update(published=False)

        with self.assertRaises(HTTPException) as caught:
            await self._controller()._assert_route_page_visible(
                _Req("/blog", website=site.identifier)
            )

        self.assertEqual(caught.exception.status_code, 404)

    async def test_a_published_blog_page_is_served(self):
        site, page = await self._blog_page()
        await page.update(published=True)

        await self._controller()._assert_route_page_visible(_Req("/blog", website=site.identifier))

    async def test_staff_still_see_it_while_it_is_down(self):
        """They browse the live site to check a page and read its state off the toolbar —
        unpublished means the PUBLIC cannot see it, not that nobody can."""
        site, page = await self._blog_page()
        await page.update(published=False)

        await self._controller(groups=["website_admin"])._assert_route_page_visible(
            _Req("/blog", website=site.identifier)
        )

    async def test_a_path_no_app_claims_is_left_alone(self):
        await self._controller()._assert_route_page_visible(_Req("/about"))
