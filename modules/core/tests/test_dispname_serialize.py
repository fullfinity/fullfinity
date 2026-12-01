# SPDX-License-Identifier: Apache-2.0
"""
Computed fields (display_name and any @Model.calculate field) must populate under BATCHED
hydration — i.e. when a query returns multiple records and the ORM runs the compute method
once with the full RecordList.

Regression for a class of bug where a compute override operated on `self` directly
(`self.display_name = ...`) instead of iterating `for record in self:` — which silently set
the attribute on the RecordList wrapper, leaving each record's value empty on a multi-record
query (single-record paths masked it). This reproduces the customer-dropdown-empty offline bug
via the exact list/grid query path.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import elevate


class TestDispnameSerialize(TestCase):
    async def setUp(self):
        await super().setUp()
        admin = await self.ensure_admin_user()
        self.act_as(admin)

    async def test_dispname_populated_for_batched_grid_query(self):
        from fullfinity.engine.api.api import fetch_model_data, get_registry

        Contact = get_model("Contact")
        with elevate():
            await Contact.create(name="Pinnacle Design Co.", is_customer=True)
            await Contact.create(name="Oasis Interiors LLC", is_customer=True)

            # EXACT grid request: card fields + the /api/query route's field extension
            # (which appends display_name). MULTIPLE rows -> batched hydration.
            fields = ["image", "name", "state_country", "email", "categories", "active"]
            fields.extend(
                ["id", "created_date", "identifier", "updated_date", "created_by", "updated_by", "display_name"]
            )
            data, count = await fetch_model_data(
                "Contact",
                filter_str="Q(is_customer=True)",
                fields=fields,
                model_registry=get_registry("Contact"),
            )

        self.assertTrue(data, "expected the contact rows back")
        for row in data:
            self.assertTrue(
                row.get("display_name"),
                f"every row must have a non-empty display_name under batched hydration; got {row.get('display_name')!r}",
            )
        names = {row.get("display_name") for row in data}
        self.assertIn("Pinnacle Design Co.", names)
        self.assertIn("Oasis Interiors LLC", names)
