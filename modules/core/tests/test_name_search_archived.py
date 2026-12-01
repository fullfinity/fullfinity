# SPDX-License-Identifier: Apache-2.0
"""
Name search inside a list must find records regardless of their archived state, delegating
the active scope to the list's own filter.

Regression for a bug where applying an explicit `active=False` filter and then typing a name
search returned nothing: `fetch_model_data` resolves the search term to candidate ids via
`Model.name_search`, which independently re-applied the default `active=True` filter — so it
only matched *active* records, and the id-intersection with the `active=False` main query was
always empty. The fix has name_search resolve candidates across archived records too, letting
the main query enforce the active scope.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import elevate


class TestNameSearchArchived(TestCase):
    async def setUp(self):
        await super().setUp()
        admin = await self.ensure_admin_user()
        self.act_as(admin)

    async def test_name_search_finds_archived_record_when_filtered_active_false(self):
        from fullfinity.engine.api.api import fetch_model_data, get_registry

        Contact = get_model("Contact")
        with elevate():
            active = await Contact.create(name="Zephyr Active Co.", is_customer=True)
            archived = await Contact.create(name="Zephyr Archived Co.", is_customer=True, active=False)

            registry = get_registry("Contact")

            # List filtered to archived-only + name search "Zephyr": must surface the archived row.
            data, _ = await fetch_model_data(
                "Contact",
                filter_str="Q(active=False)",
                name_search=["Zephyr"],
                fields=["id", "name", "active", "display_name"],
                model_registry=registry,
            )
            names = {row.get("name") for row in data}
            self.assertIn(
                "Zephyr Archived Co.",
                names,
                "archived record matching the search term must appear when the list filters active=False",
            )
            self.assertNotIn(
                "Zephyr Active Co.",
                names,
                "active record must be excluded by the active=False list filter",
            )

            # Default list (active-only) + same search: only the active row, archived stays hidden.
            data, _ = await fetch_model_data(
                "Contact",
                name_search=["Zephyr"],
                fields=["id", "name", "active", "display_name"],
                model_registry=registry,
            )
            names = {row.get("name") for row in data}
            self.assertIn("Zephyr Active Co.", names)
            self.assertNotIn(
                "Zephyr Archived Co.",
                names,
                "the default active scope must still hide archived rows from a plain name search",
            )
