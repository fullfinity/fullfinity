# SPDX-License-Identifier: Apache-2.0
"""The Blog Grid section shows the site's posts, chosen by its settings, wherever it is drawn.

It showed "No blog posts found." on every site: the live page fetched posts only for a `source`
setting the section never had, wrote them into the section's SAVED settings where the template
never looked, under key names the template did not read; and the builder's preview had no way
to get them at all. Now the section declares a `data_provider`, which the live page, the preview
of a saved section and of a new one all call with the section's settings.

Run: ./fullfinity-server -c config.yaml test --module blog -k blog_grid_section
"""

import base64
import re
from datetime import datetime

from fullfinity.engine.base import get_model
from fullfinity.engine.jinja_filters import create_translate_function
from fullfinity.engine.testing import TestCase

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAACgL6qfAAAAFklEQVR4nGP8//8/AzbAxIAH"
    "jEqSKAkAr3sD/8Ns1UcAAAAASUVORK5CYII="
)


class TestBlogGridSection(TestCase):
    async def setUp(self):
        company = await get_model("Company").filter().first()
        if not company:
            self.skipTest("no company fixture")
        self.website = (await get_model("Website").create(
            name="Grid Site", code="grid-site", company=company,
        ))[0]
        self.page = (await get_model("WebPage").create(
            name="Grid Home", slug="grid-home", website=self.website.id, published=True,
        ))[0]
        category = (await get_model("BlogCategory").create(name="Roasting", slug="grid-roasting"))[0]
        BlogPost = get_model("BlogPost")
        image = f"cover.png;image/png;base64,{base64.b64encode(PNG).decode()}"
        self.posts = await BlogPost.create([
            {"title": "Grid Oldest", "slug": "grid-oldest", "website": self.website, "status": "Published",
             "published_date": datetime(2026, 1, 5, 12, 0), "view_count": 90},
            {"title": "Grid Middle", "slug": "grid-middle", "website": self.website, "status": "Published",
             "published_date": datetime(2026, 6, 5, 12, 0), "category": category, "featured_image": image},
            {"title": "Grid Newest", "slug": "grid-newest", "website": self.website, "status": "Published",
             "published_date": datetime(2026, 11, 10, 12, 0), "excerpt": "Fresh from the roaster."},
            {"title": "Grid Draft", "slug": "grid-draft", "website": self.website, "status": "Draft",
             "published_date": datetime(2026, 12, 1, 12, 0)},
        ])

    async def _section(self, **settings):
        section = await get_model("WebsitePageSection").create_from_template(
            template_identifier="blog_grid", page_id=self.page.id,
        )
        if settings:
            await section.update(settings_data=settings)
        return section

    async def _live(self, section, **context) -> str:
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        return await WebControllerWebsite()._render_block(section, {
            "_website_id": self.website.id, "t": create_translate_function({}), **context,
        })

    async def test_the_live_page_shows_the_latest_published_posts(self):
        section = await self._section()
        html = await self._live(section)

        self.assertNotIn("No blog posts found.", html)
        # Newest first, three by default; the draft is not the public's to read.
        self.assertIn("Grid Newest", html)
        self.assertIn("Grid Middle", html)
        self.assertIn("Grid Oldest", html)
        self.assertNotIn("Grid Draft", html)
        self.assertLess(html.index("Grid Newest"), html.index("Grid Middle"))
        self.assertIn('href="/blog/grid-newest"', html)
        self.assertIn("Fresh from the roaster.", html)
        self.assertIn("/blog/category/grid-roasting", html)
        # The cover is a rendition with a choice of sizes, never the upload itself.
        self.assertTrue(re.search(r'src="/filestore/view/\d+\?s=512"', html), "no sized cover image")
        self.assertIn("srcset=", html)
        self.assertFalse(re.search(r'/filestore/view/\d+"', html), "a cover is drawn at full size")

    async def test_rendering_writes_nothing_into_the_saved_settings(self):
        section = await self._section(heading="Latest")
        await self._live(section)
        self.assertEqual(section.settings_data, {"heading": "Latest"})
        stored = await get_model("WebsitePageSection").filter(id=section.id).first()
        self.assertEqual(stored.settings_data, {"heading": "Latest"})

    async def test_the_settings_choose_the_posts(self):
        html = await self._live(await self._section(limit=1))
        self.assertIn("Grid Newest", html)
        self.assertNotIn("Grid Middle", html)

        html = await self._live(await self._section(category_filter="grid-roasting"))
        self.assertIn("Grid Middle", html)
        self.assertNotIn("Grid Newest", html)

        # A slug that names no category is an empty grid, not every post on the site.
        html = await self._live(await self._section(category_filter="no-such-category"))
        self.assertIn("No blog posts found.", html)

        html = await self._live(await self._section(order_by="popular", limit=1))
        self.assertIn("Grid Oldest", html)
        self.assertNotIn("Grid Newest", html)

    async def test_only_this_sites_posts(self):
        company = await get_model("Company").filter().first()
        other = (await get_model("Website").create(name="Other Site", code="grid-other", company=company))[0]
        await get_model("BlogPost").create(
            title="Grid Elsewhere", slug="grid-elsewhere", website=other, status="Published",
            published_date=datetime(2026, 11, 30, 12, 0),
        )
        html = await self._live(await self._section())
        self.assertNotIn("Grid Elsewhere", html)

    async def test_the_builder_preview_shows_the_same_posts_for_the_settings_being_edited(self):
        section = await self._section()
        html = (await section.render_preview(settings={"limit": 1})).get("html", "")
        self.assertIn("Grid Newest", html)
        self.assertNotIn("Grid Middle", html)

    async def test_a_newly_added_section_previews_with_the_sites_posts(self):
        template = await get_model("WebsiteSectionTemplate").filter(identifier="blog_grid").first()
        result = await template.render_fragment(settings={}, website_id=self.website.id)
        self.assertFalse(result.get("error"), result.get("error"))
        self.assertIn("Grid Newest", result["html"])

    async def test_dates_are_written_for_the_reader(self):
        # A public page's render context carries the reader's formatting locale, and the grid's
        # `|date` reads it like every other date on the page.
        html = await self._live(await self._section(limit=1), _format_locale="en_AU")
        self.assertIn("10 Nov 2026", html)
