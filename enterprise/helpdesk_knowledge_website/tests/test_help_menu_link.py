# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Bridge: the help center appears in the site navigation.

The whole module is one install hook that adds a "Help" link to every website's
menu. It runs on **both install and update**, so idempotency is not a nicety —
without the `/help` URL check, every `-u all` would add another "Help" item, and
a site upgraded a few times would show a row of them.

The other property worth pinning is placement: the link is appended after the
existing top-level items rather than landing at the front of the nav, where it
would displace whatever the site owner deliberately put first.

Run with:
    ./fullfinity-server -c config.yaml test --module helpdesk_knowledge_website
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.helpdesk_knowledge_website import _ensure_help_menu_items


class HelpMenuTestBase(TestCase):
    async def setUp(self):
        self.Website = get_model("Website")
        self.WebsiteMenu = get_model("WebsiteMenu")
        self.WebsiteMenuItem = get_model("WebsiteMenuItem")

    async def _menu(self, website=None):
        """A website with one navigation menu."""
        site = website or (await self.Website.create(name="Test Site", active=True))[0]
        menu = (await self.WebsiteMenu.create(name="Main Menu", website=site.id))[0]
        return site, menu

    async def _items(self, menu):
        return await self.WebsiteMenuItem.filter(menu=menu.id).order_by("sequence ASC").all()

    async def _help_items(self, menu):
        return await self.WebsiteMenuItem.filter(menu=menu.id, url="/help").all()

    async def _all_help_items(self, menu):
        """Including archived — an ordinary filter hides exactly the rows that made the
        duplication bug invisible."""
        return await (
            self.WebsiteMenuItem.filter(menu=menu.id, url="/help").include_archived().all()
        )


class TestHelpLinkCreation(HelpMenuTestBase):
    async def test_the_hook_adds_a_help_link(self):
        _, menu = await self._menu()
        await _ensure_help_menu_items()

        items = await self._help_items(menu)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].label, "Help")
        self.assertEqual(items[0].url, "/help")

    async def test_running_it_twice_does_not_duplicate_the_link(self):
        """It runs on install AND update — every upgrade would otherwise append
        another Help item."""
        _, menu = await self._menu()
        await _ensure_help_menu_items()
        await _ensure_help_menu_items()
        await _ensure_help_menu_items()

        self.assertEqual(len(await self._help_items(menu)), 1)

    async def test_the_link_is_appended_after_existing_items(self):
        """It must not displace whatever the site owner put first."""
        _, menu = await self._menu()
        await self.WebsiteMenuItem.create(menu=menu.id, label="Home", url="/", sequence=10)
        await self.WebsiteMenuItem.create(menu=menu.id, label="Shop", url="/shop", sequence=20)

        await _ensure_help_menu_items()

        labels = [i.label for i in await self._items(menu)]
        self.assertEqual(labels[-1], "Help")

    async def test_it_is_added_as_a_top_level_item(self):
        _, menu = await self._menu()
        await _ensure_help_menu_items()

        item = (await self._help_items(menu))[0]
        self.assertIsNone(item.parent_id, "Help belongs in the main nav, not nested")

    async def test_every_menu_on_a_site_gets_the_link(self):
        site, first = await self._menu()
        second = (await self.WebsiteMenu.create(name="Footer Menu", website=site.id))[0]

        await _ensure_help_menu_items()

        self.assertEqual(len(await self._help_items(first)), 1)
        self.assertEqual(len(await self._help_items(second)), 1)

    async def test_every_active_website_gets_the_link(self):
        _, first = await self._menu()
        second_site = (await self.Website.create(name="Second Site", active=True))[0]
        _, second = await self._menu(website=second_site)

        await _ensure_help_menu_items()

        self.assertEqual(len(await self._help_items(first)), 1)
        self.assertEqual(len(await self._help_items(second)), 1)

    async def test_an_inactive_website_is_skipped(self):
        """An archived site should not be quietly edited by an upgrade."""
        site = (await self.Website.create(name="Archived Site", active=False))[0]
        menu = (await self.WebsiteMenu.create(name="Old Menu", website=site.id))[0]

        await _ensure_help_menu_items()

        self.assertEqual(await self._help_items(menu), [])

    async def test_a_site_with_no_menu_is_harmless(self):
        await self.Website.create(name="Menuless Site", active=True)
        await _ensure_help_menu_items()

    async def test_an_archived_link_is_not_recreated(self):
        """Hiding the Help link is a decision, and every upgrade used to overrule it.

        An archived item is invisible to an ordinary filter, so the presence check read "no Help
        link" and appended another one — putting Help back in the navigation of a site that had
        switched it off, and leaving one dead row behind per upgrade. Deleting the link is the
        different case, and still converges (the test below).
        """
        _, menu = await self._menu()
        await _ensure_help_menu_items()
        for item in await self._help_items(menu):
            await item.update(active=False)

        await _ensure_help_menu_items()
        await _ensure_help_menu_items()

        self.assertEqual(len(await self._help_items(menu)), 0, "the hidden link came back")
        self.assertEqual(len(await self._all_help_items(menu)), 1, "duplicate rows accumulated")

    async def test_a_manually_removed_link_comes_back_on_the_next_update(self):
        """Documents the actual behaviour: the hook is a convergence step, not a
        one-time seed. A site owner who deletes the Help link gets it back on the
        next `-u all`, because idempotency is keyed on the link being present."""
        _, menu = await self._menu()
        await _ensure_help_menu_items()
        for item in await self._help_items(menu):
            await item.delete()

        await _ensure_help_menu_items()
        self.assertEqual(len(await self._help_items(menu)), 1)
