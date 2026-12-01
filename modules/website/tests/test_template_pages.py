# SPDX-License-Identifier: Apache-2.0
"""Route-backed template pages: the app owns the live content, the owner owns the page.

A blog index, a shop listing and a cart are rendered by an app's route, but everything
around the live part is the site owner's — a hero above the posts, a newsletter block under
the catalog. The mechanism for that (a real WebPage carrying a LOCKED core section) existed
only inside ecommerce, so the blog index was a fixed template with no sections at all and
nothing could be added to it. These pin the registry that generalised it.

Run with:
    ./fullfinity-server -c config.yaml test --module website -k test_template_pages
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestTemplatePageRegistry(TestCase):
    async def _site(self, code):
        Website = get_model("Website")
        Company = get_model("Company")
        company = await Company.filter().first()
        if not company:
            return None
        return await Website.create(name=f"Site {code}", code=code, company=company)

    async def test_every_registered_type_names_a_section_that_exists(self):
        """A core section identifier that matches nothing produces a page with no content —
        and the failure is invisible, because the page still renders (empty)."""
        Registry = get_model("WebsiteTemplatePage")
        SectionTemplate = get_model("WebsiteSectionTemplate")

        for entry in await Registry.available():
            for identifier in [entry.core_section, *(entry.companion_sections or [])]:
                found = await SectionTemplate.filter(identifier__eq=identifier).first()
                self.assertIsNotNone(
                    found,
                    f"template page '{entry.page_type}' names section '{identifier}', "
                    f"which no module ships",
                )

    async def test_the_core_section_is_locked(self):
        """The core is what makes the page that page. Deletable, and a merchant removes the
        product grid from the shop and cannot get it back from the section picker."""
        Registry = get_model("WebsiteTemplatePage")
        SectionTemplate = get_model("WebsiteSectionTemplate")

        for entry in await Registry.available():
            core = await SectionTemplate.filter(identifier__eq=entry.core_section).first()
            if core:
                self.assertTrue(
                    core.locked,
                    f"'{entry.core_section}' is the core of the {entry.page_type} page but is "
                    f"not locked, so it can be deleted like an ordinary section",
                )

    async def test_a_route_resolves_to_its_registered_page(self):
        Registry = get_model("WebsiteTemplatePage")

        for path, expected in (("/shop", "shop"), ("/blog", "blog"), ("/blog/", "blog")):
            entry = await Registry.for_route(path)
            if await Registry.filter(page_type__eq=expected).first():
                self.assertIsNotNone(entry, f"{path} resolved to no template page")
                self.assertEqual(entry.page_type, expected)

    async def test_the_builder_sentinel_slug_resolves_to_the_same_page(self):
        """The builder previews these at /__blog__ while visitors see /blog. One page."""
        Registry = get_model("WebsiteTemplatePage")
        if not await Registry.filter(page_type__eq="blog").first():
            self.skipTest("blog not installed")

        self.assertEqual((await Registry.for_route("/__blog__")).page_type, "blog")

    async def test_a_child_path_is_not_claimed_by_the_index(self):
        """/blog/my-post is a POST — its own record with its own sections. A prefix match
        would open the index instead, silently editing the wrong thing."""
        Registry = get_model("WebsiteTemplatePage")

        self.assertIsNone(await Registry.for_route("/blog/my-post"))
        self.assertIsNone(await Registry.for_route("/shop/product/widget"))

    async def test_provisioning_is_idempotent_and_self_healing(self):
        """Asked twice, the same page. And a core section deleted from the builder comes
        back — the page cannot be left as a shop with no shop on it."""
        website = await self._site("tpl-provision")
        if not website:
            self.skipTest("no company fixture")
        Registry = get_model("WebsiteTemplatePage")
        entry = await Registry.filter(page_type__eq="blog").first()
        if not entry:
            self.skipTest("blog not installed")

        first = await website.get_template_page("blog")
        second = await website.get_template_page("blog")
        self.assertEqual(first.id, second.id)
        self.assertEqual(first.slug, "__blog__")
        self.assertEqual(first.page_type, "blog")

        WebsitePageSection = get_model("WebsitePageSection")
        core = await WebsitePageSection.filter(
            page__id__eq=first.id, template_identifier__eq=entry.core_section
        ).first()
        self.assertIsNotNone(core, "the page was created without its core section")

        await core.delete()
        await website.get_template_page("blog")
        healed = await WebsitePageSection.filter(
            page__id__eq=first.id, template_identifier__eq=entry.core_section
        ).first()
        self.assertIsNotNone(healed, "a deleted core section was not restored")

    async def test_an_unregistered_type_provisions_nothing(self):
        website = await self._site("tpl-unknown")
        if not website:
            self.skipTest("no company fixture")

        self.assertIsNone(await website.get_template_page("not_a_registered_type"))

    async def test_a_preview_click_on_the_public_route_opens_the_page(self):
        """The whole point of the route field: a visitor only ever sees /blog, so a click in
        the builder's preview has to reach the record behind it."""
        website = await self._site("tpl-resolve")
        if not website:
            self.skipTest("no company fixture")
        Registry = get_model("WebsiteTemplatePage")
        if not await Registry.filter(page_type__eq="blog").first():
            self.skipTest("blog not installed")

        WebPage = get_model("WebPage")
        page = await website.get_template_page("blog")
        hit = await WebPage.builder_resolve(website.id, "/blog")

        self.assertEqual(hit, {"id": page.id})

    async def test_every_template_page_is_served_at_its_sentinel_slug(self):
        """The builder previews a page at `/<slug>`, and a template page's slug is a sentinel
        (`__blog__`) that the website catch-all deliberately does not serve. Each owning app
        therefore has to publish an alias route for it — miss that and the builder canvas is a
        404 sitting next to a sections panel listing that page's own sections, which is
        exactly what shipped for the blog.

        Checked by scanning the modules' route files: the alternative is booting the whole
        HTTP app, and the failure this guards against is a missing line of source.
        """
        import glob
        import os

        Registry = get_model("WebsiteTemplatePage")
        modules_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
        sources = ""
        for path in glob.glob(os.path.join(modules_dir, "*", "routes", "*.py")):
            with open(path, "r", encoding="utf-8") as handle:
                sources += handle.read()

        missing = [
            entry.page_type
            for entry in await Registry.available()
            if f'"/__{entry.page_type}__"' not in sources
        ]
        self.assertFalse(
            missing,
            f"template page(s) {missing} have no route at their sentinel slug, so the page "
            f"builder previews them as a 404. Add `@route(\"/__<page_type>__\")` to the app "
            f"that owns the page, rendering the same content as its public route.",
        )
