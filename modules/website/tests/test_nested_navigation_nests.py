# SPDX-License-Identifier: Apache-2.0
"""A nested menu item must reach the header as a CHILD, not as another top-level link.

The navigation builder groups items by `parent_id` into a dict keyed by item id. It used to read
`item.parent` — a `ManyToOne` the query does not prefetch — so the value never matched a key,
every item was filed as top-level, and a nested menu rendered FLAT: a "Resources" group and its
five entries came out as six sibling links in the bar. No dropdown and no mega panel opened
either, because a header only draws one for an item that has children.

Nothing raised. The menu records were correct, the header was correct, and the only symptom was
a bar with too many links in it — which looks like someone's menu configuration, not a bug.

Run: ./fullfinity-server -c config.yaml test --module website -k nested_navigation
"""

import re
from pathlib import Path

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestNestedNavigationNests(TestCase):
    async def test_the_fk_id_is_what_identifies_a_parent(self):
        """`parent_id` gives the id; `parent` on an unfetched record does not.

        This is the distinction the builder got wrong, so it is pinned directly: if the ORM ever
        made `.parent` return the id too, the assertion below would stop being meaningful and
        should be revisited rather than deleted.
        """
        Website = get_model("Website")
        WebsiteMenu = get_model("WebsiteMenu")
        WebsiteMenuItem = get_model("WebsiteMenuItem")

        website = await Website.filter().first()
        self.assertIsNotNone(website, "no website to attach a menu to")

        menu = await WebsiteMenu.create(name="Nav Nesting Probe", website=website.id)
        parent = await WebsiteMenuItem.create(menu=menu[0].id, label="Resources", url="/platform")
        child = await WebsiteMenuItem.create(
            menu=menu[0].id, parent=parent[0].id, label="Blog", url="/blog"
        )

        # Re-read, so this is a record in the state the builder's query leaves them in.
        fresh = await WebsiteMenuItem.filter(id=child[0].id).first()
        self.assertEqual(
            fresh.parent_id,
            parent[0].id,
            "`parent_id` must be the parent's id — it is what the navigation builder keys on",
        )

    async def test_the_navigation_builder_reads_parent_id(self):
        """The builder must not go back to `item.parent`.

        A behavioural test would have to stand up a full render context for one dict key, so this
        pins the line itself. It is narrow on purpose: the failure it prevents is invisible at
        runtime, and the fix is a single attribute.
        """
        source = Path(__file__).resolve().parents[1] / "routes" / "web_website.py"
        text = source.read_text()

        self.assertIn(
            '"parent_id": item.parent_id',
            text,
            "the navigation builder no longer reads `item.parent_id`. Reading `item.parent` "
            "instead makes every nested menu item render as a top-level link, with no dropdown "
            "and no mega panel, and nothing raises.",
        )
        self.assertFalse(
            re.search(r'"parent_id":\s*item\.parent\b(?!_id)', text),
            "the navigation builder reads `item.parent`, which the query does not prefetch — "
            "nested menus will render flat.",
        )
