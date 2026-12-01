# SPDX-License-Identifier: Apache-2.0
"""Statistics over a relation, answered by the database.

`fetch_related` + `len(...)` pulls every child row with all of its columns across the
wire and builds one object per row to produce a single number. An aggregate returns one
row per parent and materialises nothing. On a real table (292 parents, 5576 children, 24
columns) that is 18.5ms against 1.4ms, and the gap widens with child width and fan-out.

This pins the layer everything else is built on: that a FILTER predicate binds its
parameters to the right positions. A misnumbered bind does not raise — it compares
against the neighbouring value — so the filtered counts here are checked against
independently computed answers rather than against each other.

Run: ./fullfinity-server -c config.yaml test --module core -k Aggregate
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Count, Q
from fullfinity.engine.testing import TestCase


class FilteredAnnotationTest(TestCase):
    """`annotate(x=Count(filter=Q(...)))` — the coalescing primitive."""

    async def _country_with_contacts(self):
        """One country, six contacts, three of which match the filter."""
        Country = get_model("Country")
        Contact = get_model("Contact")
        country = await Country.create(name="Aggregatia", code="AG")
        await Contact.create(
            [{"name": f"{'keep' if i < 3 else 'drop'}-{i}", "country": country.id} for i in range(6)]
        )
        return country

    async def test_filter_narrows_the_count(self):
        country = await self._country_with_contacts()
        Contact = get_model("Contact")

        rows = (
            await Contact.filter(country=country.id)
            .order_by()
            .annotate(
                total=Count(),
                kept=Count(filter=Q(name__startswith="keep")),
            )
            .group_by("country__id")
            .all()
        )

        self.assertEqual(len(rows), 1, "expected one group for the one country")
        self.assertEqual(rows[0]["total"], 6)
        self.assertEqual(rows[0]["kept"], 3)

    async def test_several_filters_coalesce_into_one_query(self):
        """Two filtered aggregates in ONE query must not contaminate each other.

        This is the shape that makes an aggregate cheap — three statistics over one
        relation ride in a single grouped query — and also the shape where misnumbered
        parameters hide, because each FILTER binds its own values.
        """
        country = await self._country_with_contacts()
        Contact = get_model("Contact")

        rows = (
            await Contact.filter(country=country.id)
            .order_by()
            .annotate(
                kept=Count(filter=Q(name__startswith="keep")),
                dropped=Count(filter=Q(name__startswith="drop")),
                total=Count(),
            )
            .group_by("country__id")
            .all()
        )

        self.assertEqual(rows[0]["kept"], 3)
        self.assertEqual(rows[0]["dropped"], 3)
        self.assertEqual(rows[0]["total"], 6)
        self.assertEqual(
            rows[0]["kept"] + rows[0]["dropped"],
            rows[0]["total"],
            "the two filters overlap or leak — one predicate is binding the other's value",
        )

    async def test_a_filter_agrees_with_the_same_predicate_as_a_where(self):
        """The FILTER path and the WHERE path must answer identically.

        Both go through `Q.parse`, so a disagreement means the filtered form is binding
        or scoping differently — which is exactly the failure a self-consistent test
        above would still pass.
        """
        country = await self._country_with_contacts()
        Contact = get_model("Contact")

        filtered = (
            await Contact.filter(country=country.id)
            .order_by()
            .annotate(kept=Count(filter=Q(name__startswith="keep")))
            .group_by("country__id")
            .all()
        )
        via_where = await Contact.filter(
            country=country.id, name__startswith="keep"
        ).count()

        self.assertEqual(filtered[0]["kept"], via_where)

    async def test_a_many_to_many_groups_through_the_join_table(self):
        """The query shape a ManyToMany aggregate emits.

        A OneToMany groups by a foreign key the child already carries. A ManyToMany has no
        such column — the link lives in a third table — so the aggregate queries the TARGET
        model grouped by the REVERSE relation and lets the query builder join through. If
        that shape does not resolve, every M2M aggregate silently has no rows to group and
        reports 0 for everyone, so it is checked directly rather than assumed.
        """
        User = get_model("User")
        Group = get_model("Group")
        admin = await self.ensure_admin_user()
        await admin.fetch_related("groups")
        expected = len(admin.groups or [])
        if not expected:
            self.skipTest("the admin user has no groups — nothing to group by")

        rows = (
            await Group.filter(users__in=[admin.id])
            .order_by()
            .annotate(group_count=Count())
            .group_by("users__id")
            .all()
        )
        by_user = {row["users__id"]: row["group_count"] for row in rows}

        self.assertEqual(
            by_user.get(admin.id),
            expected,
            "grouping a ManyToMany by its reverse relation did not reproduce the "
            "membership count — the through table is not being joined",
        )

    async def test_a_relational_predicate_filters_rather_than_being_dropped(self):
        """A traversal in a filter must narrow the count, not evaporate.

        `Q.parse` resolves a to-one traversal without a join clause of its own, so the
        predicate lands inside the FILTER intact. The danger is the opposite of a crash:
        a predicate that renders as nothing reports the unfiltered total, which reads as
        a plausible number. Testing a MATCHING and a NON-matching value separates the
        two — a dropped predicate answers 6 to both.
        """
        country = await self._country_with_contacts()
        Contact = get_model("Contact")

        rows = (
            await Contact.filter(country=country.id)
            .order_by()
            .annotate(
                matching=Count(filter=Q(country__name="Aggregatia")),
                missing=Count(filter=Q(country__name="Nowhereland")),
            )
            .group_by("country__id")
            .all()
        )

        self.assertEqual(rows[0]["matching"], 6)
        self.assertEqual(
            rows[0]["missing"],
            0,
            "a non-matching relational predicate still counted every row — the filter "
            "rendered as nothing and the aggregate is reporting the unfiltered total",
        )
