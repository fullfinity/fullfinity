# SPDX-License-Identifier: Apache-2.0
"""A site nobody has built yet must not answer its own root URL with a server error.

Reported from production: `https://cloud.fullfinity.com/` served
`{"detail":"No layout defined for page ''"}`. Nothing there was misconfigured. Installing
this module ships a Website and a Home page (`data/default_website.yaml`), and sections only
ever arrive from the builder or from `demo/` — so on every non-demo install the homepage
exists with nothing on it, the renderer found no layout, and the front door of the product
returned a 500 to the public.

What the module ships now is a homepage with a coming-soon section on it, so the ordinary
install renders a real page rather than relying on any of the fallbacks below. The fallbacks
are what is left when someone empties or re-points the page themselves:

  * the root URL resolves the homepage itself — one with no sections is the same situation as
    having no homepage at all, which already had a graceful answer (`/app`);
  * any other page with no sections has nothing to show the public, which is the answer the
    all-blocks-rendered-empty case below it already gives: 404, not 500.

A SYSTEM page is the one case that stays a 500: those ship their layout with the module, so
an empty one really is a broken install and we want to hear about it.

And the homepage cannot simply be deleted: `Website.homepage` is SET NULL, so deleting it
takes `/` away from a live site without raising anything — and the module recreates the page
on the next update anyway, so the deletion does not even stay done.

Run: ./fullfinity-server -c config.yaml test --module website -k unbuilt_homepage
"""

from fastapi import HTTPException

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Req:
    """The parts of a request these paths read."""

    def __init__(self, path="/", **params):
        self.query_params = params
        self.cookies = {}
        self.headers = {}
        self.url = type("_Url", (), {"path": path})()


class _Controller:
    """Fixtures shared by both halves."""

    def _controller(self):
        """A `web` controller composed the way the router composes one.

        `WebControllerWebsite` on its own is one fragment of a chain: no base renderer to
        delegate to and none of the shared helpers the 404 page is drawn with. The per-request
        composition the router does is keyed on the installed modules of a live database and
        is not built for a test database, so the pair is stacked here in the same order —
        extension in front, base behind.
        """
        from fullfinity.modules.core.routes.web import WebController
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        class _ComposedWeb(WebControllerWebsite, WebController):
            pass

        return _ComposedWeb()

    _scratch = None

    async def _scratch_site(self):
        """A site of this test's own, made once and reused.

        Fixtures used to create pages with no website at all. That is no longer allowed —
        a page belonging to no site is reachable from nowhere and escapes the per-site slug
        uniqueness check — and it was never what these tests meant: each one is about how ONE
        site behaves, so it gets one.
        """
        if self._scratch is None:
            company = await get_model("Company").filter().first()
            self._scratch = (await get_model("Website").create(
                name="Unbuilt Fixture Site", company=company.id, active=True
            ))[0]
        return self._scratch

    async def _page(self, name, slug, **vals):
        if "website" not in vals and not vals.get("is_system"):
            vals["website"] = (await self._scratch_site()).id

        # A new site is provisioned with a home page, so the empty slug is already taken —
        # asking for it means "the site's home page", not "a second one", which the slug
        # rule would refuse anyway.
        if slug == "" and vals.get("website"):
            existing = await get_model("WebPage").filter(
                website__id__eq=vals["website"], slug__eq=""
            ).first()
            if existing:
                await existing.update(name=name, published=True)
                return existing

        return (await get_model("WebPage").create(name=name, slug=slug, published=True, **vals))[0]

    async def _section(self, page):
        return (await get_model("WebPageLayout").create(page=page.id, order=1))[0]


class TestAnUnbuiltHomepageSendsTheVisitorToTheApp(TestCase, _Controller):
    """What the root URL does with a homepage that has no sections.

    The site is supplied directly rather than through domain routing: which website a host
    resolves to is a separate question with its own tests, and what is pinned here is the
    decision taken once a site is in hand.
    """

    async def _site_controller(self, homepage, code):
        """A controller serving one site whose homepage is `homepage`.

        `render_page` records instead of rendering: what the root URL owns is the decision of
        WHETHER to hand the homepage over, and the 500 came from what happens after it does —
        pinned by the next class. So the two halves stay separable, and this one fails on the
        decision rather than on whatever the renderer would go on to raise.
        """
        controller = self._controller()
        website = (
            await get_model("Website").create(
                name="Unbuilt Site", code=code, domain="", active=True
            )
        )[0]
        await homepage.update(website=website.id)
        await website.update(homepage=homepage.id)

        async def _site(_request):
            return await get_model("Website").filter(id=website.id).first()

        async def _render(_request, path):
            self.served.append(path)
            return "rendered"

        self.served = []
        controller._get_website_for_request = _site
        controller.render_page = _render
        return controller

    async def test_a_homepage_with_no_sections_is_not_served(self):
        homepage = await self._page("Home", "")
        controller = await self._site_controller(homepage, "unbuilt")

        response = await controller.root(_Req())

        self.assertEqual(
            self.served,
            [],
            "the root URL handed a homepage with no sections to the renderer, which is where "
            "the 500 came from — a site nobody has built has nothing to render",
        )
        self.assertEqual(
            response.status_code,
            404,
            "a site with nothing at `/` has to answer the visitor itself",
        )

    async def test_the_visitor_is_not_sent_to_the_staff_login(self):
        homepage = await self._page("Home", "")
        controller = await self._site_controller(homepage, "unbuilt-visitor")

        response = await controller.root(_Req())

        self.assertNotIn(
            "location",
            {k.lower() for k in response.headers},
            "whoever typed the bare domain is a website VISITOR: bouncing them to /app "
            "answers a shopper with the staff login screen",
        )
        self.assertIn(
            b"<html",
            bytes(response.body),
            "the answer has to be the site's own page — header, footer and all",
        )

    async def test_an_install_with_no_site_still_falls_back_to_the_app(self):
        controller = self._controller()

        async def _no_site(_request):
            return None

        controller._get_website_for_request = _no_site

        response = await controller.root(_Req())

        self.assertEqual(response.status_code, 307)
        self.assertEqual(
            response.headers["location"],
            "/app",
            "with no site on the install there is no public surface to answer with, so the "
            "root belongs to the product — the base controller's own behaviour",
        )

    async def test_a_built_homepage_is_still_served(self):
        homepage = await self._page("Home", "")
        await self._section(homepage)
        controller = await self._site_controller(homepage, "built")

        response = await controller.root(_Req())

        self.assertEqual(self.served, [""], "a homepage with sections stopped being served")
        self.assertEqual(response, "rendered")


class TestAPageWithNoSectionsIsNotAServerError(TestCase, _Controller):
    """The rule underneath, in the shared renderer.

    The page and its (absent) sections are supplied through the two documented fetch hooks so
    that the only thing left deciding the outcome is the empty-layout branch itself.
    """

    async def _render(self, page):
        # The composed controller, so this goes through the website controller's normal-mode
        # render into the base branch under test — the same chain a request takes.
        controller = self._controller()

        async def _no_db_redirect(_request, _path):
            return None

        async def _context(_request, _path):
            return {}

        async def _page(_path):
            return page

        async def _entries(_page):
            return []

        controller._handle_database_selection = _no_db_redirect
        controller._get_request_context = _context
        controller._get_page = _page
        controller._get_layout_entries = _entries
        with self.assertRaises(HTTPException) as raised:
            await controller.render_page(_Req("/unbuilt-fixture"), "unbuilt-fixture")
        return raised.exception

    async def test_a_content_page_with_no_sections_is_a_404(self):
        page = await self._page("Unbuilt", "unbuilt-fixture")

        error = await self._render(page)

        self.assertEqual(
            error.status_code,
            404,
            "a page nobody has added sections to answered the public with a server error; "
            "having no content is the same answer as having none that renders",
        )

    async def test_a_system_page_with_no_layout_is_still_a_500(self):
        page = await self._page("Login Fixture", "unbuilt-system-fixture", is_system=True)

        error = await self._render(page)

        self.assertEqual(
            error.status_code,
            500,
            "a system page ships its layout with the module, so an empty one is a broken "
            "install and has to stay loud",
        )


class TestTheShippedHomepageHasSomethingOnIt(TestCase, _Controller):
    """The install itself, not a fallback.

    The starter section is created by the install hook, under one condition: the homepage has
    no sections. That condition is why it cannot be a `data/` record — a record is created by
    its identifier alone, so shipping it that way put a SECOND hero on every site that had
    already built its homepage (reported from the live demo site, where the update added a
    duplicate below the owner's edited banner).
    """

    async def _default_home(self):
        website = await get_model("Website").filter(is_default=True).first()
        self.assertIsNotNone(website, "the module ships a default website")
        await website.fetch_related("homepage")
        return website, website.homepage

    async def test_the_default_site_has_a_homepage_with_a_section(self):
        _website, homepage = await self._default_home()

        self.assertIsNotNone(homepage, "post_install links the shipped Home page as homepage")
        sections = await get_model("WebPageLayout").filter(page=homepage.id).all()

        self.assertTrue(
            sections,
            "the shipped homepage has no sections, so a fresh install has nothing to render "
            "at its own root — the state that used to answer with a 500",
        )

    async def test_the_homepage_is_served_rather_than_redirected(self):
        controller = self._controller()
        _website, homepage = await self._default_home()
        served = []

        async def _render(_request, path):
            served.append(path)
            return "rendered"

        controller.render_page = _render

        await controller.root(_Req())

        self.assertEqual(
            served,
            [""],
            "the root URL fell back to /app on a site whose homepage the module itself "
            "populated — the fallback is for a page someone emptied, not for a fresh install",
        )

    async def test_a_page_that_already_has_content_is_left_alone(self):
        """The bug this replaced: a second hero underneath the owner's own."""
        from fullfinity.modules.website import _seed_starter_homepage

        website, homepage = await self._default_home()
        before = await get_model("WebPageLayout").filter(page=homepage.id).count()

        await _seed_starter_homepage(website)

        self.assertEqual(
            await get_model("WebPageLayout").filter(page=homepage.id).count(),
            before,
            "seeding added a section to a homepage that already had content — on a built "
            "site that is a duplicate hero appearing under the owner's own",
        )

    async def test_an_empty_homepage_gets_exactly_one_section_however_often_it_runs(self):
        from fullfinity.modules.website import _seed_starter_homepage

        home = await self._page("Home", "")
        website = (
            await get_model("Website").create(name="Bare", code="seed", domain="", active=True)
        )[0]
        await home.update(website=website.id)
        await website.update(homepage=home.id)

        # Twice, because the hook runs on every update as well as on install.
        await _seed_starter_homepage(website)
        await _seed_starter_homepage(website)

        sections = await get_model("WebPageLayout").filter(page=home.id).all()
        self.assertEqual(len(sections), 1, "the starter section is not idempotent across updates")
        self.assertEqual(sections[0].settings_data.get("heading"), "Coming soon")


class TestAHomepageCannotBeDeletedOutFromUnderTheSite(TestCase, _Controller):
    """Deleting the page a website points at.

    `Website.homepage` is SET NULL, so this used to succeed silently and leave the site with
    no `/` at all — while the next module update recreated the page regardless.
    """

    async def _site_with_home(self, code):
        """A site and the home page it was created with.

        Creating a site provisions a home page and points the site at it, so this no longer
        builds one — building a second would now be refused, and moving a page between sites
        left the first site's `homepage` still pointing at it.
        """
        company = await get_model("Company").filter().first()
        website = (
            await get_model("Website").create(
                name="Site", code=code, domain="", active=True, company=company.id
            )
        )[0]
        home = await get_model("WebPage").filter(
            website__id__eq=website.id, slug__eq=""
        ).first()
        return website, home

    async def test_deleting_the_homepage_is_refused(self):
        from fullfinity.engine.base import UserError

        _website, home = await self._site_with_home("del-guard")

        with self.assertRaises(UserError):
            await home.delete()

        self.assertIsNotNone(
            await get_model("WebPage").filter(id=home.id).first(),
            "the site's root URL was deleted out from under it",
        )

    async def test_the_message_names_the_page_and_the_site(self):
        from fullfinity.engine.base import UserError

        website, home = await self._site_with_home("del-msg")

        with self.assertRaises(UserError) as raised:
            await home.delete()

        message = str(raised.exception)
        self.assertIn(home.name, message)
        self.assertIn(website.name, message)

    async def test_re_pointing_the_website_first_lets_it_go(self):
        website, home = await self._site_with_home("del-repoint")
        replacement = await self._page("New Home", "new-home")
        await replacement.update(website=website.id)

        await website.update(homepage=replacement.id)
        await home.delete()

        self.assertIsNone(
            await get_model("WebPage").filter(id=home.id).first(),
            "replacing a homepage has to stay ordinary work — the guard is about the page a "
            "site is CURRENTLY pointing at",
        )

    async def test_an_ordinary_page_still_deletes(self):
        page = await self._page("Just A Page", "just-a-page")

        await page.delete()

        self.assertIsNone(await get_model("WebPage").filter(id=page.id).first())
