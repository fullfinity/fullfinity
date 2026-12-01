# SPDX-License-Identifier: Apache-2.0
"""Fixture for schema change 8 — pages and menus that belong to no website.

`WebPage.website` and `WebsiteMenu.website` were optional and the Pages form let the field
be left blank, so a database can hold content that belongs to no site. Such a page is
reachable from nowhere (the catch-all resolves a site and filters by it) and it escapes the
per-site slug uniqueness check, which is written as "if this page has a website" — so two of
them could claim the same URL with nothing objecting.

Both models now refuse a blank on write. This pins the repair for the rows that predate it.

Run: ./fullfinity-server -c config.yaml test --module website -k orphaned_content_migration
"""

from fullfinity.engine.base import ValidationError, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.modules.website.migrations import adopt_orphaned_website_content
from fullfinity.engine.testing import TestCase


class TestOrphanedContentMigration(TestCase):
    # Declared here so the helper can read it without getattr, which app code in this tree
    # does not use.
    _holding = None

    async def _default_site(self):
        Website = get_model("Website")
        site = await Website.filter(is_default=True, active=True).first()
        return site or await Website.filter(active=True).order_by("id ASC").first()

    async def _holding_site(self):
        """A throwaway site to create orphans-to-be on. Made once per test."""
        if self._holding is None:
            company = await get_model("Company").filter().first()
            self._holding = (await get_model("Website").create(
                name="Orphan Holding Site", company=company.id, active=True
            ))[0]
        return self._holding

    async def _orphan_page(self, name, slug):
        """A page with no website — which the model now refuses, so it is written raw.

        Writing it through the ORM would hit the very validation this migration exists to
        retro-fit, and a fixture that cannot create the broken state proves nothing about
        the repair.
        """
        WebPage = get_model("WebPage")
        # Parked on a scratch site rather than the default one: the page has to be created
        # somewhere legal before its website can be cleared, and creating it on the default
        # site would trip the very slug collision one of these tests is about.
        holding = await self._holding_site()
        page = (await WebPage.create(
            name=name, slug=slug, website=holding.id, published=True
        ))[0]
        # Raw SQL, and `_table_name` rather than a hardcoded string: the state under test is
        # one the ORM now refuses to write, and spelling the table out by hand would make
        # this fixture silently stop reproducing it if the table were ever renamed.
        await env_ctx.get().execute_sql(
            f'UPDATE "{WebPage._table_name}" SET website_id = NULL WHERE id = $1', page.id
        )
        return page

    async def test_an_orphan_page_is_adopted_by_the_default_site(self):
        site = await self._default_site()
        page = await self._orphan_page("Stranded", "stranded-page")

        await adopt_orphaned_website_content(env_ctx.get())

        stored = await get_model("WebPage").filter(id=page.id).first()
        self.assertEqual(
            stored.website_id, site.id, "the stranded page was left belonging to no site"
        )

    async def test_a_colliding_orphan_is_left_alone(self):
        """Its URL is the one thing about it we must not invent."""
        site = await self._default_site()
        await get_model("WebPage").create(
            name="Real About", slug="about-collide", website=site.id, published=True
        )
        orphan = await self._orphan_page("Orphan About", "about-collide")

        await adopt_orphaned_website_content(env_ctx.get())

        stored = await get_model("WebPage").filter(id=orphan.id).first()
        self.assertIsNone(
            stored.website_id,
            "the orphan was adopted onto a site where its URL is already taken",
        )

    async def test_system_pages_stay_site_less(self):
        """Login and password reset are shared by every site and rendered without one."""
        WebPage = get_model("WebPage")
        system_pages = await WebPage.filter(is_system=True).all()
        if not system_pages:
            self.skipTest("no system pages in the fixture set")

        await adopt_orphaned_website_content(env_ctx.get())

        for page in system_pages:
            stored = await WebPage.filter(id=page.id).first()
            self.assertIsNone(
                stored.website_id,
                f"system page {stored.name!r} was given a website, which scopes it to one site",
            )

    async def test_running_it_twice_changes_nothing(self):
        page = await self._orphan_page("Twice", "twice-page")
        await adopt_orphaned_website_content(env_ctx.get())
        first = (await get_model("WebPage").filter(id=page.id).first()).website_id
        await adopt_orphaned_website_content(env_ctx.get())
        second = (await get_model("WebPage").filter(id=page.id).first()).website_id
        self.assertEqual(first, second)


class TestBlankWebsiteIsRefusedNow(TestCase):
    async def test_a_page_without_a_website_is_rejected(self):
        with self.assertRaises(ValidationError):
            await get_model("WebPage").create(name="No Site", slug="no-site-page", published=True)

    async def test_a_menu_without_a_website_is_rejected(self):
        with self.assertRaises(ValidationError):
            await get_model("WebsiteMenu").create(name="No Site Menu", identifier="no_site_menu")

    async def test_a_system_page_may_still_have_none(self):
        """And must actually END UP with none — asserting only that it was created would
        pass just as happily while the page was being scoped to one site.

        That is not hypothetical: seeding the field from `_default_get` was tried, and it
        gave every newly created system page a website while the SEEDED ones escaped purely
        because the default site does not exist yet when core's templates load. Login and
        password reset are shared by every site; scoping them to one makes them unreachable
        from the others.
        """
        WebPage = get_model("WebPage")
        page = (await WebPage.create(
            name="System Fixture", slug="system-fixture-page", is_system=True
        ))[0]

        stored = await WebPage.filter(id=page.id).first()
        self.assertIsNotNone(stored.id)
        self.assertIsNone(
            stored.website_id,
            "a system page was given a website, which scopes login and password reset to "
            "a single site",
        )
