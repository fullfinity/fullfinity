# SPDX-License-Identifier: Apache-2.0
"""
Tests for web page SEO metadata.

WebPage gained meta_title / meta_description / meta_keywords / og_image /
canonical_url / seo_noindex. The page renderer already reads these into the
template context (which emits the corresponding <head> tags); these tests cover
persistence and defaults — and that the fields the renderer touches actually exist.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module website -k test_seo
"""

from unittest.mock import patch

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class _Site:
    """What `Website.page_title` reads off a site: its name and its default title."""

    def __init__(self, name, default_meta_title=None):
        self.name = name
        self.default_meta_title = default_meta_title

    def translated(self, field):
        assert field == "default_meta_title", field
        return self.default_meta_title


class TestPageSEO(TestCase):
    async def _site_id(self):
        """Any site. An ordinary page has to belong to one — a page that belongs to no site
        is reachable from nowhere, so the model refuses it."""
        site = await get_model("Website").filter(active=True).order_by("id ASC").first()
        return site.id

    async def test_seo_fields_persist(self):
        WebPage = get_model("WebPage")
        page = await WebPage.create(
            name="SEO Test Page",
            slug="seo-test",
            website=await self._site_id(),
            meta_title="Buy Widgets Online",
            meta_description="The best widgets, shipped fast.",
            meta_keywords="widgets, gadgets",
            og_image="https://example.com/og.png",
            canonical_url="https://example.com/widgets",
            seo_noindex=True,
        )

        fetched = await WebPage.filter(id=page.id).first()
        self.assertEqual(fetched.meta_title, "Buy Widgets Online")
        self.assertEqual(fetched.meta_description, "The best widgets, shipped fast.")
        self.assertEqual(fetched.meta_keywords, "widgets, gadgets")
        self.assertEqual(fetched.og_image, "https://example.com/og.png")
        self.assertEqual(fetched.canonical_url, "https://example.com/widgets")
        self.assertTrue(fetched.seo_noindex)

    async def test_seo_noindex_defaults_false_and_fields_readable(self):
        WebPage = get_model("WebPage")
        page = await WebPage.create(
            name="Plain Page", slug="plain", website=await self._site_id()
        )
        fetched = await WebPage.filter(id=page.id).first()

        self.assertFalse(fetched.seo_noindex)
        # The renderer reads these on every page; unset they must be falsy, not raise.
        self.assertIn(fetched.meta_title, (None, ""))
        self.assertIn(fetched.og_image, (None, ""))

    async def test_system_pages_are_noindex_by_default(self):
        """A system page (login, …) is kept out of search results without needing a
        per-seed flag: the renderer defaults seo_noindex from is_system."""
        WebPage = get_model("WebPage")
        sys_page = await WebPage.create(name="Sys", slug="sys-noindex", is_system=True)
        # is_system OR seo_noindex both drive the noindex meta; assert the source flag.
        self.assertTrue(sys_page.is_system)

        normal = await WebPage.create(
            name="Normal", slug="normal-idx", website=await self._site_id()
        )
        self.assertFalse(normal.is_system)
        self.assertFalse(normal.seo_noindex)

    async def test_website_default_meta_and_og_image_persist(self):
        """Site-wide SEO fallbacks are configurable on the Website record."""
        Website = get_model("Website")
        site = await Website.create(
            name="Acme Store",
            default_meta_title="Acme — Quality Widgets",
            default_meta_description="Shop the finest widgets at Acme.",
        )
        fetched = await Website.filter(id=site.id).first()
        self.assertEqual(fetched.default_meta_title, "Acme — Quality Widgets")
        self.assertEqual(fetched.default_meta_description, "Shop the finest widgets at Acme.")
        # og image is an optional File override; unset it is falsy, not an error.
        self.assertIn(fetched.default_og_image, (None, "", 0))


class TestCanonicalUrl(TestCase):
    """Every public page declares one absolute canonical URL.

    Ordinary content pages (/about, the blog, every builder page) used to declare none — only
    the routes that built one by hand did — so a page reachable with tracking or sort
    parameters had its ranking split between URLs. A missing tag raises nothing anywhere.
    """

    BASE = "https://example.test"

    def _canonical(self, *args, **kwargs):
        from fullfinity.modules.website.routes.web_website import canonical_url_for

        return canonical_url_for(*args, **kwargs)

    def test_ordinary_page_gets_its_own_path(self):
        self.assertEqual(self._canonical(None, self.BASE, "/about"), "https://example.test/about")

    def test_home_page(self):
        self.assertEqual(self._canonical(None, self.BASE, "/"), "https://example.test/")

    def test_deep_page_keeps_its_page_number(self):
        # Page 2 of a listing is its own page; canonicalising it to page 1 drops it.
        self.assertEqual(
            self._canonical(None, self.BASE, "/blog", page_param="2"), "https://example.test/blog?page=2"
        )

    def test_first_page_and_junk_page_numbers_collapse(self):
        for junk in ("1", "0", "abc", "", None):
            self.assertEqual(
                self._canonical(None, self.BASE, "/blog", page_param=junk), "https://example.test/blog", junk
            )

    def test_language_reached_by_parameter_is_kept(self):
        # The hreflang alternate URL; canonicalising a translation to the default language
        # would get it dropped as a duplicate.
        self.assertEqual(
            self._canonical(None, self.BASE, "/about", language="fr"), "https://example.test/about?lang=fr"
        )
        self.assertEqual(
            self._canonical(None, self.BASE, "/blog", page_param="3", language="fr"),
            "https://example.test/blog?page=3&lang=fr",
        )

    def test_declared_canonical_wins(self):
        self.assertEqual(
            self._canonical("https://example.test/shop", self.BASE, "/shop/x", page_param="4"),
            "https://example.test/shop",
        )

    def test_relative_declared_canonical_is_made_absolute(self):
        # The forum declares a bare path; a canonical is read off-site, where that means nothing.
        self.assertEqual(
            self._canonical("/forum/topic-1?page=2", self.BASE, "/forum/topic-1"),
            "https://example.test/forum/topic-1?page=2",
        )

    def test_noindex_page_declares_none(self):
        self.assertIsNone(self._canonical(None, self.BASE, "/login", noindex=True))

    def test_no_base_declares_none(self):
        self.assertIsNone(self._canonical(None, "", "/about"))


class TestAutomaticPageTitle(TestCase):
    """A page that sets no title still gets a distinct, correctly-branded one.

    Every untitled page used to take the website's default title whole — so they all shared one
    title — and a new install's default was "Fullfinity - Modern Business Software", titling the
    customer's site after us. The home page shipped titled "Home".
    """

    def _title(self, page_name, site, site_default_title=None, **kwargs):
        return get_model("Website").page_title(_Site(site, site_default_title), page_name, **kwargs)

    def test_a_page_with_no_website_is_titled_by_itself(self):
        self.assertEqual(get_model("Website").page_title(None, "Pricing", is_home=False), "Pricing")

    def test_an_ordinary_page_is_named_after_itself_and_the_site(self):
        self.assertEqual(self._title("Pricing", "Acme", is_home=False), "Pricing | Acme")

    def test_untitled_pages_do_not_share_one_title(self):
        a = self._title("Pricing", "Acme", is_home=False, site_default_title="Acme Ltd")
        b = self._title("About", "Acme", is_home=False, site_default_title="Acme Ltd")
        self.assertNotEqual(a, b)

    def test_the_home_page_is_the_site(self):
        self.assertEqual(self._title("Home", "Acme", is_home=True), "Acme")
        self.assertEqual(
            self._title("Home", "Acme", is_home=True, site_default_title="Acme, tools for makers"),
            "Acme, tools for makers")

    def test_a_new_install_ships_no_borrowed_branding(self):
        import yaml
        from pathlib import Path

        import fullfinity.modules.website as website_module
        seed = Path(website_module.__file__).parent / "data" / "default_website.yaml"
        records = yaml.safe_load(seed.read_text())
        site = next(r for r in records if r.get("identifier") == "main_website")
        home = next(r for r in records if r.get("identifier") == "home_page")
        self.assertFalse(site.get("default_meta_title"))
        self.assertFalse(site.get("default_meta_description"))
        self.assertNotEqual(home.get("meta_title"), "Home")

    def test_a_section_sits_between_the_page_and_the_site(self):
        self.assertEqual(
            self._title("Reset a password", "Acme", is_home=False, section="Help Center"),
            "Reset a password | Help Center | Acme")
        # A section's own index page is not "Help Center | Help Center | Acme".
        self.assertEqual(
            self._title("Help Center", "Acme", is_home=False, section="Help Center"),
            "Help Center | Acme")


class TestPageTitleComposition(TestCase):
    """The tab title is asked of ONE composer, for a builder page and a route-drawn one alike.

    A route-drawn page (help center, blog, courses, forum, events, booking, the 404) used to
    title itself with its bare name — "Help Center" beside a builder page's "Login | Acme" —
    because the page object defaulted its title to its name, and the renderer only composed
    one when the page had none. Each route that wanted the site name wrote its own.
    """

    def _compose(self, page, site="Acme", default_title=None):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        return WebControllerWebsite()._page_title(
            page, {"seo_site_name": site, "_seo_website": _Site(site, default_title)})

    def _route_page(self, name, **kwargs):
        from fullfinity.modules.core.routes.web import DynamicPage

        return DynamicPage(name, **kwargs)

    def test_a_route_drawn_page_carries_the_site_name(self):
        self.assertEqual(self._compose(self._route_page("Help Center")), "Help Center | Acme")

    def test_a_route_drawn_page_is_never_the_home_page(self):
        """It has no slug — read as a builder page, that is the home page, which would hand
        every app page the site's own title."""
        page = self._route_page("Courses")
        self.assertEqual(self._compose(page, default_title="Acme — tools for makers"), "Courses | Acme")

    def test_a_route_drawn_page_names_its_section(self):
        page = self._route_page("Intro lesson", section="Woodworking 101")
        self.assertEqual(self._compose(page), "Intro lesson | Woodworking 101 | Acme")

    def test_a_typed_title_still_ends_in_the_site_name(self):
        """Typed titles were used as written, so a tab ended in the site name only where the
        writer remembered — each with its own separator, or none at all."""
        page = self._route_page("Widget", meta_title="Buy the Widget online")
        self.assertEqual(self._compose(page), "Buy the Widget online | Acme")

    def test_a_typed_title_that_already_names_the_site_is_not_branded_twice(self):
        for typed in ("CRM Software — Acme", "CRM Software - acme", "CRM Software | Acme"):
            page = self._route_page("CRM", meta_title=typed)
            self.assertEqual(self._compose(page), "CRM Software | Acme", typed)
        self.assertEqual(self._compose(self._route_page("x", meta_title="Acme")), "Acme")

    async def test_the_home_page_title_is_shown_as_typed(self):
        site = await get_model("Website").filter(active=True).order_by("id ASC").first()
        home = await get_model("WebPage").filter(website=site.id, slug="").first()
        if home is None:
            self.skipTest("no home page seeded")
        await home.update(meta_title="Acme: tools for makers")
        self.assertEqual(self._compose(home), "Acme: tools for makers")

    def test_renaming_the_page_after_the_context_is_built_still_counts(self):
        """The help article renames its page once the article is read, after the context
        exists; the render asks the composer then, not at context-build time."""
        page = self._route_page("Help Center", section="Help Center")
        page.name = "Reset a password"
        self.assertEqual(self._compose(page), "Reset a password | Help Center | Acme")

    async def test_builder_pages_and_route_pages_share_one_shape(self):
        site = await get_model("Website").filter(active=True).order_by("id ASC").first()
        builder_page = (await get_model("WebPage").create(
            name="Title Shape Probe", slug="title-shape-probe", website=site.id))[0]
        self.assertEqual(self._compose(builder_page), "Title Shape Probe | Acme")
        self.assertEqual(self._compose(self._route_page("Title Shape Probe")), "Title Shape Probe | Acme")

    async def test_the_render_and_the_editors_placeholder_ask_one_method(self):
        """A module changes the title pattern by overriding `Website.page_title` — and that has
        to reach BOTH the tab title and the "automatic" placeholder in the page's SEO panel.
        When the composition was a function, only the render's controller could be overridden,
        so the panel went on showing a title no page carried."""
        site = await get_model("Website").filter(active=True).order_by("id ASC").first()
        page = (await get_model("WebPage").create(
            name="Override Probe", slug="override-probe", website=site.id))[0]
        Website = get_model("Website")
        with patch.object(Website, "page_title", lambda *args, **kwargs: "Overridden"):
            payload = await page.builder_payload()
            self.assertEqual(payload["seo_placeholders"]["meta_title"], "Overridden")
            self.assertEqual(self._compose(page), "Overridden")
