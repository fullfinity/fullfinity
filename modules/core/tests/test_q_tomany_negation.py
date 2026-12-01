# SPDX-License-Identifier: Apache-2.0
"""
Tests for negated predicates that traverse a to-many relation (ManyToMany /
OneToMany) in Q expressions.

A negative match across a collection ("categories does not contain 'x'",
"categories is none of […]", "has no child named …") must compile to a
correlated NOT EXISTS — NOT to `NOT(<left-join predicate>)`, which leaks parents
that have a *non-matching* sibling child and drops parents with no children at
all. These tests pin the correct set semantics for both failure modes.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module core -k test_q_tomany_negation
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.Q import Q
from fullfinity.engine.base import get_model


class TestQManyToManyNegation(TestCase):
    """Negated ManyToMany subfield filters (Contact.categories → ContactCategory)."""

    async def setUp(self):
        Contact = get_model("Contact")
        ContactCategory = get_model("ContactCategory")

        self.vip = await ContactCategory.create(name="VIP")
        self.urgent = await ContactCategory.create(name="Urgent")
        self.cold = await ContactCategory.create(name="Cold Lead")

        # A: [VIP, Urgent]  B: [Urgent]  C: [Cold]  D: no categories
        self.a = await Contact.create(
            name="Neg A", entity_type="Company",
            categories=[["link", [self.vip.id, self.urgent.id]]],
        )
        self.b = await Contact.create(
            name="Neg B", entity_type="Company",
            categories=[["link", self.urgent.id]],
        )
        self.c = await Contact.create(
            name="Neg C", entity_type="Company",
            categories=[["link", self.cold.id]],
        )
        self.d = await Contact.create(name="Neg D", entity_type="Company")

    async def _companies(self, q):
        Contact = get_model("Contact")
        rows = await Contact.filter(q, name__startswith="Neg ").all()
        return {r.id for r in rows}

    async def test_negtm_positive_contains_unchanged(self):
        """Sanity: positive contains still matches only the tagged record."""
        ids = await self._companies(Q(categories__name__icontains="VIP"))
        self.assertEqual(ids, {self.a.id})

    async def test_negtm_does_not_contain_excludes_leak_and_keeps_empty(self):
        """'categories does not contain VIP' → A excluded (has VIP), and the
        sibling-leak (A also has Urgent) must NOT re-admit it; D (no categories)
        must be included."""
        ids = await self._companies(Q(categories__name__nicontains="VIP"))
        self.assertNotIn(self.a.id, ids)          # has VIP → out (no sibling leak)
        self.assertIn(self.b.id, ids)             # only Urgent → in
        self.assertIn(self.c.id, ids)             # only Cold → in
        self.assertIn(self.d.id, ids)             # NO categories → in (not dropped)

    async def test_negtm_is_not_exact(self):
        """'categories is not <VIP>' (single value → niexact) → A excluded (has
        VIP), the Urgent sibling doesn't leak it; B/C/D kept."""
        ids = await self._companies(Q(categories__name__niexact="VIP"))
        self.assertNotIn(self.a.id, ids)
        self.assertIn(self.b.id, ids)
        self.assertIn(self.c.id, ids)
        self.assertIn(self.d.id, ids)

    async def test_negtm_is_none_of_membership(self):
        """'categories is none of [Urgent]' (NOT IN by name) → excludes A and B,
        keeps C and the empty D."""
        ids = await self._companies(Q(categories__name__nin=["Urgent"]))
        self.assertNotIn(self.a.id, ids)
        self.assertNotIn(self.b.id, ids)
        self.assertIn(self.c.id, ids)
        self.assertIn(self.d.id, ids)

    async def test_negtm_is_none_of_multi(self):
        """'is none of [VIP, Cold Lead]' keeps only records with neither."""
        ids = await self._companies(Q(categories__name__nin=["VIP", "Cold Lead"]))
        self.assertNotIn(self.a.id, ids)          # has VIP
        self.assertIn(self.b.id, ids)             # only Urgent
        self.assertNotIn(self.c.id, ids)          # has Cold Lead
        self.assertIn(self.d.id, ids)             # empty

    async def test_negtm_is_any_of_positive_membership(self):
        """Positive 'is any of' (name IN) still works via the join path."""
        ids = await self._companies(Q(categories__name__in=["VIP", "Cold Lead"]))
        self.assertEqual(ids, {self.a.id, self.c.id})

    async def test_negtm_structural_invert_equality(self):
        """`~Q(categories__name="VIP")` (STRUCTURAL negation via `~`, not a `__ne` lookup)
        must compile to the same correlated NOT EXISTS: A excluded (has VIP, the Urgent
        sibling must not leak it back), and the childless D kept. This is the shape that
        previously compiled to `NOT(<left-join predicate>)` and over-counted / leaked."""
        ids = await self._companies(~Q(categories__name="VIP"))
        self.assertNotIn(self.a.id, ids)          # has VIP → out, no sibling leak
        self.assertIn(self.b.id, ids)
        self.assertIn(self.c.id, ids)
        self.assertIn(self.d.id, ids)             # NO categories → in (not dropped)

    async def test_negtm_structural_invert_membership_in(self):
        """`~Q(categories__name__in=[…])` (structural negation of a membership IN)."""
        ids = await self._companies(~Q(categories__name__in=["VIP", "Cold Lead"]))
        self.assertNotIn(self.a.id, ids)          # has VIP
        self.assertIn(self.b.id, ids)             # only Urgent
        self.assertNotIn(self.c.id, ids)          # has Cold Lead
        self.assertIn(self.d.id, ids)             # empty

    async def test_negtm_structural_invert_count_is_distinct(self):
        """A structural `~Q(m2m…)` filtered `.count()` must count DISTINCT parents, not
        fanned-out join rows — A has two categories, so a join-based negation would drop or
        double-count it. Count of companies with no 'VIP' category = B, C, D = 3."""
        Contact = get_model("Contact")
        n = await Contact.filter(~Q(categories__name="VIP"), name__startswith="Neg ").count()
        self.assertEqual(n, 3)


class TestQOneToManyNegation(TestCase):
    """Negated OneToMany subfield filters (Contact.contacts → child Contacts)."""

    async def setUp(self):
        Contact = get_model("Contact")

        self.p1 = await Contact.create(name="OtmNeg P1", entity_type="Company")
        self.p2 = await Contact.create(name="OtmNeg P2", entity_type="Company")
        self.p3 = await Contact.create(name="OtmNeg P3", entity_type="Company")

        await Contact.create(name="John Child", entity_type="Person", parent=self.p1)
        await Contact.create(name="Jane Child", entity_type="Person", parent=self.p1)
        await Contact.create(name="Bob Child", entity_type="Person", parent=self.p2)

    async def _parents(self, q):
        Contact = get_model("Contact")
        rows = await Contact.filter(q, name__startswith="OtmNeg ").all()
        return {r.id for r in rows}

    async def test_negtm_has_no_child_named(self):
        """'contacts does not contain a child named John' → P1 excluded (and the
        Jane sibling must not leak it back); P2 and the childless P3 included."""
        ids = await self._parents(Q(contacts__name__nicontains="John"))
        self.assertNotIn(self.p1.id, ids)         # has John, Jane sibling doesn't leak it
        self.assertIn(self.p2.id, ids)            # only Bob
        self.assertIn(self.p3.id, ids)            # no children → in (not dropped)
