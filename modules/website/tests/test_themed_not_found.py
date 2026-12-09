# SPDX-License-Identifier: Apache-2.0
"""A site's 404 belongs to that site.

A visitor who mistypes a URL has not left the website, so handing them a bare standalone page
tells them they have. The 404 is now an ordinary editable page (`page_type` "404") rendered
through the same pipeline as the shop and the blog index, which is what gives it the site's
header, footer, theme and type — and lets an owner put a search box or their best posts
around the message.

`static/404.html` keeps its job as the last-resort answer: no website module, no site for the
host, or a failure that happened before either could be resolved. That path is exercised by
the handler's fallback, not here.

Run: ./fullfinity-server -c config.yaml test --module website -k themed_not_found
"""

from html import unescape

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Req:
    def __init__(self, path="/no-such-page", **params):
        self.query_params = params
        self.headers = {}
        self.url = type("_Url", (), {"path": path})()
        self.cookies = {}


class TestThemedNotFound(TestCase):
    def _controller(self):
        """The COMPOSED web controller, as a request gets it.

        Instantiating the website's own class alone gives an object without the base
        controller's helpers — the composition is per database, built from what is installed.
        """
        from fullfinity.engine.controller import compose_controllers_for_db, get_controller
        from fullfinity.engine.module_registry import get_installed_modules

        db = self.env.db_name
        installed = set(get_installed_modules(db) or [])
        composed = compose_controllers_for_db(db, installed).get("web")
        if composed is None or not hasattr(composed, "render_not_found"):
            # The harness does not always hand back a registry with this database's
            # extensions in it. The MRO is what is under test — website's method calling the
            # base controller's helpers — so build the same one the request would get.
            from fullfinity.modules.website.routes.web_website import WebControllerWebsite

            from fullfinity.modules.core.routes.web import WebController

            # Built through the controller metaclass, the way composition itself builds it —
            # plain `type()` cannot mix the two bases.
            composed = type(WebController)(
                "_ComposedWeb", (WebControllerWebsite, WebController), {}
            )
        return composed()

    async def test_the_404_page_is_a_registered_template_page(self):
        entry = await get_model("WebsiteTemplatePage").for_route("/__404__")

        self.assertIsNotNone(entry, "nothing declares the 404 page, so the builder cannot open it")
        self.assertEqual(entry.page_type, "404")
        self.assertEqual(
            entry.core_section,
            "not_found_message",
            "the page's locked body is what makes it a 404 rather than an empty page",
        )

    async def test_its_core_section_ships(self):
        template = await get_model("WebsiteSectionTemplate").filter(
            identifier__eq="not_found_message"
        ).first()

        self.assertIsNotNone(template, "the 404 page's core section is not installed")

    async def test_the_site_renders_its_own_not_found_page(self):
        site = await get_model("Website").filter().first()
        if not site:
            self.skipTest("no website is installed")

        html = await self._controller().render_not_found(_Req(website=site.identifier))

        self.assertTrue(html, "the site produced no 404 page, so every visitor gets the bare one")
        # The words are the page's own: its message section took the sample text of the theme
        # the site had when the page was made (Business says "This clause is missing"), and a
        # blank heading falls back to the template's plain one.
        page = await site.get_template_page("404")
        section = await get_model("WebPageLayout").filter(
            page__id__eq=page.id, template_identifier__eq="not_found_message"
        ).first()
        heading = (section.settings_data or {}).get("heading") or "This page could not be found"
        self.assertIn(
            heading,
            unescape(html),
            "the rendered page does not carry the not-found message",
        )


class TestTheNotFoundRenderDoesNotReAskThePathsQuestions(TestCase):
    """Drawing the 404 must not trip over the reason it is being drawn.

    Its render goes through the same context builder as every page, and that builder asks two
    questions about the request's path: is this address redirected, and is the page behind it
    published. Both are already answered — one of them is usually WHY a 404 is being drawn —
    so asking again raised a second 404 inside the handler for the first, which fell through
    to the standalone page. The symptom was a themed 404 that silently never appeared.
    """

    def _controller(self):
        from fullfinity.engine.controller import get_controller
        from fullfinity.modules.core.routes.web import WebController
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        return type(WebController)("_ComposedWeb", (WebControllerWebsite, WebController), {})()

    async def test_an_unpublished_path_still_gets_the_themed_page(self):
        site = await get_model("Website").filter().first()
        if not site:
            self.skipTest("no website is installed")
        # Any route-backed page will do; with only the website installed the 404 page is the
        # one that exists — and it is the sharpest case, since drawing it is what re-asks.
        page = await site.get_template_page("404")
        await page.update(published=False)

        controller = self._controller()

        async def _groups():
            return ["core_portal"]

        controller._group_names = _groups

        html = await controller.render_not_found(_Req("/__404__", website=site.identifier))

        self.assertTrue(
            html,
            "the 404 render answered its own path's publication check with a 404, so every "
            "visitor to an unpublished page got the standalone page instead of the site's",
        )

    async def test_the_flag_does_not_outlive_the_render(self):
        """Controllers are reused across requests; left standing it would disable both gates
        for whoever asked next."""
        site = await get_model("Website").filter().first()
        if not site:
            self.skipTest("no website is installed")
        controller = self._controller()

        await controller.render_not_found(_Req("/anything", website=site.identifier))

        self.assertFalse(controller._rendering_not_found)


class TestTheBackButtonCanBeHidden(TestCase):
    """The 404 section's Show Back switch: on shows the Go Back button, a saved false hides it.
    The base template read it through `default(true, true)`, which turns every falsy value into
    true, so the switch did nothing (fullfinity#294). Every shipped copy of the template is held
    to it, so a theme's own 404 cannot bring the bug back."""

    def _templates(self):
        import glob
        import os

        import fullfinity

        root = os.path.dirname(os.path.abspath(fullfinity.__file__))
        repo = os.path.dirname(root)
        return sorted(glob.glob(os.path.join(root, "modules", "website*", "templates", "not_found_message.jinja"))
                      + glob.glob(os.path.join(repo, "custom", "*", "templates", "not_found_message.jinja")))

    def test_switching_it_off_hides_the_button(self):
        from fullfinity.modules.website._template_macros import compile_template

        templates = self._templates()
        self.assertTrue(templates, "found no 404 templates to check")
        for path in templates:
            with open(path, encoding="utf-8") as fh:
                template = compile_template(fh.read())
            # A page renders over the shipped defaults, where show_back is true.
            shown = template.render(settings={"show_back": True}, section_id=1, theme_variables={})
            hidden = template.render(settings={"show_back": False}, section_id=1, theme_variables={})
            self.assertIn("Go Back", shown, f"{path}: the button is missing with Show Back on")
            # Shipped hidden and marked, for the website script to reveal only to a visitor who
            # came from another page of the site (fullfinity#299).
            import re

            self.assertTrue(re.search(r"<a[^>]*data-back-link[^>]*\shidden[\s>]", shown),
                            f"{path}: Go Back is not shipped hidden with data-back-link")
            self.assertNotIn("history.back()", shown, f"{path}: Go Back carries its own inline script")
            self.assertNotIn("Go Back", hidden, f"{path}: Show Back switched off still shows the button")
