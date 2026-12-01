# SPDX-License-Identifier: Apache-2.0
"""Chaining builds a NEW queryset. The one you are holding never changes under you.

Two defects, both of which produced a wrong ANSWER rather than an error:

* `filter()` (and every other chaining method) mutated `self` and returned it, so a base
  query could not be reused. `base.filter(company=1)` and `base.filter(company=2)` were the
  same object, and the second read came back scoped to both companies — a multi-company
  read answering a question nobody asked.
* Keyword conditions were stored in a DICT keyed by the lookup string, so two conditions on
  one lookup collapsed into one. `.filter(name__icontains="a").filter(name__icontains="b")`
  silently dropped the first, and the query answered half the question.

The identity-map fast path had the same shape: it read `id` out of the condition set and
answered from the cache without checking whether anything ELSE was being asked.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.models import elevate
from fullfinity.engine.testing import TestCase


class QuerySetIsImmutableTest(TestCase):
    async def _contacts(self, names):
        Contact = get_model("Contact")
        for name in names:
            await Contact.create(name=name, is_customer=True)

    async def test_a_base_query_can_be_reused(self):
        with elevate():
            Contact = get_model("Contact")
            await self._contacts(["zz_imm_alpha", "zz_imm_bravo"])

            base = Contact.filter(name__startswith="zz_imm_")
            alpha = await base.filter(name__endswith="alpha").all()
            bravo = await base.filter(name__endswith="bravo").all()

            self.assertEqual([c.name for c in alpha], ["zz_imm_alpha"])
            # Before: `bravo` inherited `endswith alpha` from the first call and came back
            # empty — the base query had been narrowed permanently by a derived one.
            self.assertEqual([c.name for c in bravo], ["zz_imm_bravo"])
            # And the base itself is untouched by either.
            self.assertEqual(len(await base.all()), 2)

    async def test_two_conditions_on_one_lookup_are_both_applied(self):
        with elevate():
            Contact = get_model("Contact")
            await self._contacts(["zz_dup_pro_max", "zz_dup_pro_mini"])

            both = await (
                Contact.filter(name__icontains="zz_dup_pro")
                .filter(name__icontains="max")
                .all()
            )
            # Keyed by lookup string, the second condition replaced the first and this
            # returned BOTH rows.
            self.assertEqual([c.name for c in both], ["zz_dup_pro_max"])

    async def test_chaining_returns_a_different_object(self):
        Contact = get_model("Contact")
        base = Contact.filter(is_customer=True)
        for derive in (
            lambda q: q.filter(name="x"),
            lambda q: q.exclude(name="x"),
            lambda q: q.order_by("name ASC"),
            lambda q: q.limit(5),
            lambda q: q.offset(5),
            lambda q: q.values("id"),
            lambda q: q.prefetch_related("company"),
            lambda q: q.include_archived(),
            lambda q: q.distinct(),
        ):
            derived = derive(base)
            self.assertIsNot(derived, base)
            # ...and shares no mutable state with it.
            self.assertIsNot(derived.filters, base.filters)
            self.assertIsNot(derived._raw_q_objects, base._raw_q_objects)

    async def test_exclude_still_excludes(self):
        # `exclude` used to call `self.filter(...)` for its SIDE EFFECT. Once chaining
        # copies, that side effect lands on a clone that is thrown away — so `exclude()`
        # would have become a no-op, letting every row through.
        with elevate():
            Contact = get_model("Contact")
            await self._contacts(["zz_exc_keep", "zz_exc_drop"])
            kept = await (
                Contact.filter(name__startswith="zz_exc_")
                .exclude(name__endswith="drop")
                .all()
            )
            self.assertEqual([c.name for c in kept], ["zz_exc_keep"])

    async def test_the_cache_fast_path_does_not_ignore_the_rest_of_the_question(self):
        # `filter(id=N, <something else>)` used to read the id, hit the identity map and
        # return the record — without checking the other condition. A row that does not
        # match, returned as if it did.
        with elevate():
            Contact = get_model("Contact")
            await self._contacts(["zz_fast_path"])
            record = await Contact.filter(name="zz_fast_path").first()

            hit = await (
                Contact.filter(id=record.id, name="zz_fast_path")
                .skip_calculated_fields().all()
            )
            self.assertEqual([c.id for c in hit], [record.id])

            miss = await (
                Contact.filter(id=record.id, name="zz_definitely_not_this_name")
                .skip_calculated_fields().all()
            )
            self.assertEqual(miss, [])
