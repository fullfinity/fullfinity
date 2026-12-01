# SPDX-License-Identifier: Apache-2.0
"""A saved redirect has to be obeyed by whichever route serves the path.

Reported: a redirect from `/blog` to `/` saved cleanly and did nothing. `_check_redirect` was
reachable from exactly one place — the website's catch-all — so redirects worked for ordinary
pages and were silently ignored for every path an app owns: the blog, the shop, the cart, an
event, a course, a product. Those are precisely the URLs a growing site moves.

Run: ./fullfinity-server -c config.yaml test --module website -k redirects_apply_everywhere
"""

from fastapi import HTTPException

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Req:
    def __init__(self, path, **params):
        self.query_params = params
        self.headers = {}
        self.url = type("_Url", (), {"path": path})()


class TestRedirectsApplyEverywhere(TestCase):
    def _controller(self):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        return WebControllerWebsite()

    async def _redirect(self, source, destination, redirect_type="301"):
        return (
            await get_model("WebsiteRedirect").create(
                source_path=source, destination=destination, redirect_type=redirect_type, active=True
            )
        )[0]

    async def test_a_redirect_on_an_app_path_is_obeyed(self):
        await self._redirect("/blog", "/")

        with self.assertRaises(HTTPException) as caught:
            await self._controller()._assert_not_redirected(_Req("/blog"))

        self.assertEqual(caught.exception.status_code, 301)
        self.assertEqual(
            caught.exception.headers.get("Location"),
            "/",
            "the redirect fired without saying where to go, which is not a redirect",
        )

    async def test_a_temporary_redirect_keeps_its_status(self):
        await self._redirect("/shop", "/catalogue", redirect_type="302")

        with self.assertRaises(HTTPException) as caught:
            await self._controller()._assert_not_redirected(_Req("/shop"))

        self.assertEqual(caught.exception.status_code, 302)

    async def test_a_path_with_no_rule_is_left_alone(self):
        await self._controller()._assert_not_redirected(_Req("/blog/some-post"))

    async def test_an_inactive_rule_does_nothing(self):
        # A path no installed site ships a redirect for — a site's own rule would answer instead.
        redirect = await self._redirect("/a-retired-test-page", "/gone")
        await redirect.update(active=False)

        await self._controller()._assert_not_redirected(_Req("/a-retired-test-page"))

    async def test_the_builder_preview_is_not_redirected(self):
        """Otherwise a rule pointing away from a page would make that page uneditable."""
        await self._redirect("/blog", "/")
        controller = self._controller()
        controller._preview_mode = True

        await controller._assert_not_redirected(_Req("/blog"))


class TestARedirectStaysRevocable(TestCase):
    """Deactivating a rule has to be observable by someone who already followed it.

    A 301 carrying no cache directive is cacheable by heuristic and browsers keep it for as
    long as they like. So the rule outlived its own record: an editor who tested `/blog → /`
    and then deactivated the rule kept being sent to `/` by their own browser, with nothing
    the server could do to reach it, while incognito correctly showed the unpublished page's
    404. The status code still states the MEANING of the move — 301 stays permanent, so a
    search engine carries link equity across it — and `no-store` keeps the decision ours.
    """

    def _controller(self):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        return WebControllerWebsite()

    async def _redirect(self, source, destination, redirect_type="301"):
        return (
            await get_model("WebsiteRedirect").create(
                source_path=source, destination=destination, redirect_type=redirect_type, active=True
            )
        )[0]

    async def test_the_catch_alls_redirect_is_not_cached(self):
        await self._redirect("/old-page", "/new-page")

        response = await self._controller()._check_redirect(_Req("/old-page"), "/old-page")

        self.assertIn("no-store", response.headers.get("cache-control", ""))

    async def test_an_app_paths_redirect_is_not_cached_either(self):
        await self._redirect("/blog", "/")

        with self.assertRaises(HTTPException) as caught:
            await self._controller()._assert_not_redirected(_Req("/blog"))

        self.assertIn(
            "no-store",
            caught.exception.headers.get("Cache-Control", ""),
            "the redirect an app path raises is the one an editor tests first, so it is "
            "exactly the one that must stay revocable",
        )

    async def test_it_still_says_where_to_go(self):
        """The cache headers must not have displaced the Location."""
        await self._redirect("/moved", "/arrived")

        with self.assertRaises(HTTPException) as caught:
            await self._controller()._assert_not_redirected(_Req("/moved"))

        self.assertEqual(caught.exception.headers.get("Location"), "/arrived")
        self.assertEqual(caught.exception.status_code, 301)


class TestARedirectOutranksUnpublished(TestCase):
    """Retiring a section of a site is: take the page down, point its URL at a replacement.

    Both settings are about the same address, and if "unpublished" is answered first the two
    cancel out — the visitor gets a 404 from a URL its owner explicitly rerouted.
    """

    def _controller(self):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        controller = WebControllerWebsite()

        async def _groups():
            return ["core_portal"]

        controller._group_names = _groups
        return controller

    async def test_the_redirect_wins(self):
        import inspect

        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        source = inspect.getsource(WebControllerWebsite._build_render_context)
        redirect_at = source.index("_assert_not_redirected(")
        published_at = source.index("_assert_route_page_visible(")
        self.assertLess(
            redirect_at,
            published_at,
            "the publication check runs first, so an unpublished page with a redirect on it "
            "answers 404 instead of sending the visitor where its owner said to",
        )
