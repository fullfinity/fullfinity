# SPDX-License-Identifier: Apache-2.0
"""Uninstalling Blog takes its menu link with it.

Installing Blog adds a Blog link to every site menu. Uninstalling it left that link in place,
pointing at a route nothing serves any more: a navigation item that opened a 404 from every page
of the site, found when a screenshot database had Blog removed.

Run: ./fullfinity-server -c config.yaml test --module blog -k uninstall_removes_menu_link
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.blog import pre_uninstall


class TestUninstallRemovesMenuLink(TestCase):
    async def test_the_blog_link_goes_and_other_links_stay(self):
        Item = get_model("WebsiteMenuItem")
        menu = await get_model("WebsiteMenu").filter().first()
        self.assertIsNotNone(menu, "no website menu to add a link to")
        await Item.create(menu=menu.id, label="Blog (test)", url="/blog", sequence=990)
        kept = (await Item.create(menu=menu.id, label="Contact (test)", url="/contact", sequence=991))[0]

        await pre_uninstall()

        self.assertEqual(await Item.filter(url__eq="/blog").include_archived().count(), 0)
        self.assertIsNotNone(await Item.filter(id=kept.id).first(), "only links to /blog are removed")
