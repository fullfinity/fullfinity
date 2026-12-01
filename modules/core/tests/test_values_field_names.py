# SPDX-License-Identifier: Apache-2.0
"""What `values()` accepts as a field name.

A name it can't emit a column for used to be dropped from the SELECT and read
back as None, so `values_list("order_id", flat=True)` returned [None, None, …]
and every caller filtering on the result silently matched nothing. The guard
that closed that must stay narrow: the three spellings below all DO produce a
column and must pass, and only the flat unknown name raises.

Annotation aliases and relation traversal were both wrongly rejected once —
`self.annotations` is a list of (alias, aggregate) pairs, so a `field not in
self.annotations` membership test never matches an alias. That took out every
grouped facet query in the browse panel, and reported as empty facets rather
than an error, because the endpoint treats a failed facet as "no values".
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, Count
from fullfinity.engine.exceptions import ORMError


class TestValuesFieldNames(TestCase):
    async def test_relation_is_named_without_the_id_suffix(self):
        User = get_model("User")
        with self.assertRaises(ORMError) as ctx:
            await User.filter().values("default_company_id").all()
        # The diagnostic names the spelling that works.
        self.assertIn("default_company", str(ctx.exception))

    async def test_unknown_traversal_root_still_raises(self):
        User = get_model("User")
        with self.assertRaises(ORMError):
            await User.filter().values("no_such_relation__name").all()

    async def test_annotation_alias_and_traversal_in_a_grouped_query(self):
        # The exact shape every browse facet issues: group through a relation,
        # count, and name both the traversal and the alias in values().
        User = get_model("User")
        admin = await self.ensure_admin_user()
        rows = (
            await User.filter(id=admin.id)
            .order_by()
            .annotate(user_count=Count("id"))
            .group_by("default_company__id", "default_company__name")
            .values("default_company__id", "default_company__name", "user_count")
            .all()
        )
        self.assertTrue(rows, "grouped query returned no rows")
        self.assertIn("user_count", rows[0])
        self.assertIn("default_company__id", rows[0])
        self.assertIn("default_company__name", rows[0])

    async def test_traversal_path_yields_the_joined_column(self):
        User = get_model("User")
        admin = await self.ensure_admin_user()
        await admin.fetch_related("default_company")
        if admin.default_company is None:
            raise AssertionError("expected the admin user to have a default company")

        rows = await User.filter(id=admin.id).values("default_company__name").all()
        self.assertEqual(rows[0]["default_company__name"], admin.default_company.name)
