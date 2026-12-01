# SPDX-License-Identifier: Apache-2.0
"""Regression: `QuerySet.last()` must write the SAME `_order_by` shape `order_by()` does.

A QuerySet's `_order_by` is a list of `(field, direction)` pairs — what `order_by()` builds
and what every consumer in `build_query` unpacks. `last()` wrote Django-style `"-field"`
strings into it instead, so every call raised "too many values to unpack (expected 2)" as
soon as the SQL was built: `build_query` unpacks each entry, and `"-id"` is three characters,
not a pair. Both the ordered and the unordered path were affected. Outside a single test the
method had no caller, which is how a documented API stayed wholly broken.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import elevate


class QuerySetLastTest(TestCase):
    async def _make(self, names):
        Contact = get_model("Contact")
        made = []
        for name in names:
            made.append(await Contact.create(name=name, is_customer=True))
        return made

    async def test_last_after_explicit_order_by(self):
        """The case that crashed: an explicit order, then last()."""
        with elevate():
            Contact = get_model("Contact")
            await self._make(["zz_last_alpha", "zz_last_bravo", "zz_last_charlie"])

            row = await Contact.filter(name__startswith="zz_last_").order_by("name ASC").last()
            self.assertEqual(row.name, "zz_last_charlie")

            # Reversing a DESC order yields the other end, not the same one.
            row = await Contact.filter(name__startswith="zz_last_").order_by("name DESC").last()
            self.assertEqual(row.name, "zz_last_alpha")

    async def test_last_with_multi_key_order(self):
        """Every key is reversed, not just the first."""
        with elevate():
            Contact = get_model("Contact")
            await self._make(["zz_multi_a", "zz_multi_b"])

            row = (
                await Contact.filter(name__startswith="zz_multi_")
                .order_by("is_customer ASC", "name ASC")
                .last()
            )
            self.assertEqual(row.name, "zz_multi_b")

    async def test_last_without_order_by_is_highest_id(self):
        """Documented behaviour with no order set: id descending."""
        with elevate():
            Contact = get_model("Contact")
            made = await self._make(["zz_noorder_one", "zz_noorder_two"])
            newest_id = max(m.id for m in made)

            row = await Contact.filter(name__startswith="zz_noorder_").last()
            self.assertEqual(row.id, newest_id)

    async def test_last_is_the_far_end_of_first(self):
        """last() and first() must bracket the same ordering."""
        with elevate():
            Contact = get_model("Contact")
            await self._make(["zz_ends_a", "zz_ends_m", "zz_ends_z"])

            qs = lambda: Contact.filter(name__startswith="zz_ends_").order_by("name ASC")
            self.assertEqual((await qs().first()).name, "zz_ends_a")
            self.assertEqual((await qs().last()).name, "zz_ends_z")
