# SPDX-License-Identifier: Apache-2.0
"""Which record is on screen, asked of the builder contract rather than assumed.

The admin toolbar on the live site reported `page.published` and a page-builder link built
from a WebPage id — on every page, including the ones a WebPage does not serve. On a blog
post or a product that is a different record's publish state and a link to somebody else's
page, which is why the indicator looked missing or wrong depending on where you stood.

`resolve_path` is the server-side twin of the loop the builder already runs when a link is
clicked in the preview: every installed type answers for its own paths.

Run: ./fullfinity-server -c config.yaml test --module website -k builder_resolve_path
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestResolvePath(TestCase):
    async def _website(self):
        site = await get_model("Website").filter().first()
        if not site:
            self.skipTest("no website is installed")
        return site

    async def test_a_pages_own_path_resolves_to_it(self):
        site = await self._website()
        page = (
            await get_model("WebPage").create(
                name="Resolve Fixture", slug="resolve-fixture", website=site.id, published=True
            )
        )[0]

        hit = await get_model("WebsiteBuilderContentType").resolve_path(site.id, "/resolve-fixture")

        self.assertIsNotNone(hit, "no content type claimed a path one of them serves")
        self.assertEqual(hit["id"], page.id)
        self.assertEqual(hit["identifier"], "page")
        self.assertEqual(hit["model"], "WebPage")

    async def test_a_path_no_type_serves_resolves_to_nothing(self):
        """A cart or a checkout is a real page with no record behind it. Saying so is what
        lets the toolbar leave out an edit link instead of pointing at one that cannot open."""
        site = await self._website()

        self.assertIsNone(
            await get_model("WebsiteBuilderContentType").resolve_path(site.id, "/no-such-path-here")
        )

    async def test_the_toolbar_link_it_produces_is_a_real_builder_route(self):
        """`/app/website/page-builder/<identifier>/<id>` is the form the builder registers;
        this pins the identifier half, which is what the link is built from."""
        site = await self._website()
        page = (
            await get_model("WebPage").create(
                name="Link Fixture", slug="link-fixture", website=site.id, published=False
            )
        )[0]

        hit = await get_model("WebsiteBuilderContentType").resolve_path(site.id, "/link-fixture")

        self.assertEqual(f"/app/website/page-builder/{hit['identifier']}/{hit['id']}",
                         f"/app/website/page-builder/page/{page.id}")
