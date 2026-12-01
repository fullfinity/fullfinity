# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `remove_shipped_signin_menu_item` data migration.

Every header renders its own account control, so the "Sign in" navigation entry this module
used to ship duplicated it — logged-out sites showed "Sign in" twice. The entry is no longer
shipped, but `apply_once` seed records are never re-imported, so dropping it from the data
file fixes only NEW databases; existing ones need this hook.

What matters here is the NARROWNESS. Two blunter fixes were tried and rejected:
filtering the URL at render (silently swallowed a menu item a user had deliberately added)
and a "show account menu" toggle (configuration invented to work around a layout bug). This
deletes only a record that still looks like the one we shipped, so a site that renamed or
repointed it keeps their work.

Run: ./fullfinity-server -c config.yaml test --module website -k signin_menu
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.website.migrations import remove_shipped_signin_menu_item


class TestSigninMenuMigration(TestCase):
    async def _menu(self):
        Menu = get_model("WebsiteMenu")
        site = await get_model("Website").filter(active=True).order_by("id ASC").first()
        menu, _ = await Menu.get_or_create(
            identifier="test_nav_menu", defaults={"name": "Test Nav", "website": site.id}
        )
        return menu

    async def test_removes_the_record_we_shipped(self):
        MenuItem = get_model("WebsiteMenuItem")
        menu = await self._menu()
        await MenuItem.create(identifier="nav_signin", menu=menu.id, label="Sign in", url="/app", sequence=100)

        await remove_shipped_signin_menu_item(self.env)

        left = await MenuItem.filter(identifier="nav_signin").all()
        self.assertEqual(
            len(left), 0,
            "the shipped Sign in entry survived — existing sites keep showing it twice",
        )

    async def test_leaves_an_entry_the_site_has_made_its_own(self):
        """Repointed or renamed means adopted. Deleting it would be us discarding their
        work to correct our mistake."""
        MenuItem = get_model("WebsiteMenuItem")
        menu = await self._menu()
        await MenuItem.create(
            identifier="nav_signin", menu=menu.id, label="Customer Login", url="/portal", sequence=100
        )

        await remove_shipped_signin_menu_item(self.env)

        left = await MenuItem.filter(identifier="nav_signin").all()
        self.assertEqual(
            len(left), 1,
            "a menu entry the site had repointed was deleted — the migration is too broad",
        )
        self.assertEqual(left[0].url, "/portal")

    async def test_is_a_no_op_when_there_is_nothing_to_remove(self):
        """It replays once per database via the id clock, and a fresh install never had the
        entry — so it must do nothing rather than fail."""
        await remove_shipped_signin_menu_item(self.env)
        await remove_shipped_signin_menu_item(self.env)

    async def test_a_users_own_signin_item_is_untouched(self):
        """Someone who wants Sign in in their menu keeps it: this keys on OUR identifier,
        not on the label or the URL."""
        MenuItem = get_model("WebsiteMenuItem")
        menu = await self._menu()
        await MenuItem.create(identifier="my_own_signin", menu=menu.id, label="Sign in", url="/app", sequence=50)

        await remove_shipped_signin_menu_item(self.env)

        left = await MenuItem.filter(identifier="my_own_signin").all()
        self.assertEqual(len(left), 1, "a Sign in item the user created themselves was deleted")
