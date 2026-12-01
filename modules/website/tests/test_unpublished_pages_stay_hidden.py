# SPDX-License-Identifier: Apache-2.0
"""Unpublishing a page has to take it down — including the pages an APP serves.

Reported: the blog index was unpublished in the builder and still served `/blog` to an
incognito visitor. The shop, the cart and the blog index are route-backed: an app's own
route renders them, but each HAS an editable page behind it, and that page's Published
switch is what the merchant thinks they are operating. Only the website's catch-all
consulted it, so for those pages "unpublish" changed the builder and nothing else.

The second half is what made the first half worth little anyway: `?preview=1` used to be
self-service. Anyone could append it to any URL and read every unpublished page and draft
record the route would otherwise withhold — so even a correctly gated page was one query
parameter from being public.

Run: ./fullfinity-server -c config.yaml test --module website -k unpublished_pages_stay_hidden
"""

from fastapi import HTTPException

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Req:
    def __init__(self, path, **params):
        self.query_params = params
        self.headers = {}
        self.url = type("_Url", (), {"path": path})()


class TestPreviewIsNotSelfService(TestCase):
    """Who may turn preview on.

    The ambient test user is neither an anonymous visitor nor a signed-in member of staff —
    every user the harness mints lands in the same default group — so the two callers are
    represented here by the controller's own `_group_names`, which is exactly the input the
    decision reads. What is pinned is the decision, not the registry that feeds it.
    """

    def _controller(self, groups):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        controller = WebControllerWebsite()

        async def _groups():
            return groups

        controller._group_names = _groups
        return controller

    async def test_a_visitor_cannot_turn_preview_on(self):
        controller = self._controller(["core_portal"])

        await controller._load_preview_state(_Req("/blog", preview="1"))

        self.assertFalse(
            controller._preview_mode,
            "`?preview=1` let a visitor read unpublished pages and draft records — the flag "
            "is for staff, and without it every publication check is one query parameter "
            "from being bypassed",
        )

    async def test_an_anonymous_request_cannot_either(self):
        controller = self._controller([])

        await controller._load_preview_state(_Req("/blog", preview="1"))

        self.assertFalse(controller._preview_mode)

    async def test_staff_still_get_preview(self):
        controller = self._controller(["website_admin"])

        await controller._load_preview_state(_Req("/blog", preview="1"))

        self.assertTrue(controller._preview_mode, "the builder's own preview stopped working")


class TestOneAnswerToWhoSeesUnpublished(TestCase):
    """An editor gets the same answer for an ordinary page and a route-backed one.

    The catch-all asked its own question — `website_admin` alone, read straight off
    `user_data` with none of `_group_names`' registry fallback — while the route-backed gate
    asked `_may_see_unpublished` (three groups). So one editor could open an unpublished
    `/blog` and get a 404 on an unpublished ordinary page: the same Published switch behaving
    two ways, with each half looking correct on its own.
    """

    def _controller(self, groups):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        controller = WebControllerWebsite()

        async def _groups():
            return groups

        controller._group_names = _groups
        # A real request, so `_get_page` routes to a site and the publication filter is the
        # only thing left deciding the outcome — which is the thing under test. It used to
        # pass None here and lean on the site-less branch instead; that branch served "any
        # page with this slug, from any site" and no longer exists, because on a multi-site
        # install it handed one site's page to another site's visitor.
        controller._current_request = _Req("/")
        return controller

    async def _unpublished_page(self, slug):
        site = await get_model("Website").filter(active=True).order_by("id ASC").first()
        return (
            await get_model("WebPage").create(
                name=f"Hidden {slug}", slug=slug, published=False, website=site.id
            )
        )[0]

    async def test_an_editor_can_read_an_unpublished_ordinary_page(self):
        await self._unpublished_page("gate-fixture-editor")

        page = await self._controller(["website_user"])._get_page("gate-fixture-editor")

        self.assertIsNotNone(
            page,
            "a website_user may open an unpublished /blog but not an unpublished ordinary "
            "page — the two gates disagree about who edits the site",
        )

    async def test_a_visitor_still_cannot(self):
        await self._unpublished_page("gate-fixture-visitor")

        self.assertIsNone(await self._controller(["core_portal"])._get_page("gate-fixture-visitor"))

    async def test_an_anonymous_request_still_cannot(self):
        await self._unpublished_page("gate-fixture-anon")

        self.assertIsNone(await self._controller([])._get_page("gate-fixture-anon"))


class TestNoRouteGrantsPreviewItself(TestCase):
    """Only `_load_preview_state` may turn `_preview_mode` on.

    Preview relaxes publication checks — and eLearning's, enrollment gating too — so it is
    granted to whoever edits the site. eLearning set `self._preview_mode =
    bool(request.query_params.get("preview"))` itself, which made every Enrolled-only and
    Invite-only course readable by appending `?preview=1`, while this module's own routes
    stayed correctly gated. A route may reset the flag to False; turning it on is the
    website controller's job alone.
    """

    def test_no_route_assigns_preview_mode_except_to_false(self):
        import pathlib
        import re

        allowed = "fullfinity/modules/website/routes/web_website.py"
        pattern = re.compile(r"\._preview_mode\s*=\s*(?!False\b)\S")
        offenders = []
        for root in ("fullfinity/modules", "fullfinity/enterprise", "custom"):
            for path in pathlib.Path(root).rglob("routes/*.py") if pathlib.Path(root).is_dir() else []:
                if path.as_posix() == allowed:
                    continue
                for n, line in enumerate(path.read_text().splitlines(), 1):
                    if pattern.search(line):
                        offenders.append(f"{path.as_posix()}:{n}")
        self.assertEqual(
            offenders, [],
            "these routes turn preview on themselves; call `await self._load_preview_state(request)` "
            "instead, which grants it only to site editors: " + ", ".join(offenders),
        )
