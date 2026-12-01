# SPDX-License-Identifier: Apache-2.0
"""Counting children must not build them.

A loaded collection is stored as an INDEX — a list of row positions per parent — so the
number of children is already known before a single child object exists. Reading the
relation to measure it (`len(record.children)`) throws that away: it allocates one cursor
per child and then discards every one of them to keep an integer.

That is not a rare shape. The codebase declares ~140 stored `*_count` fields and each was
computed exactly that way, so a course with 900 enrolments built 900 objects to store the
number 900, on every recompute.

`count_of` answers from the index instead. This pins both halves — the same answer as
reading the relation, and nothing materialised to get it — because a fast path that
silently disagrees with the slow one is worse than no fast path, and one that quietly
starts materialising again is invisible except in a benchmark.

Run: ./fullfinity-server -c config.yaml test --module core -k RelationCount
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase


class RelationCountTest(TestCase):
    async def _country_with_contacts(self, n=6):
        Country = get_model("Country")
        Contact = get_model("Contact")
        country = await Country.create(name="Countland", code="QQ")
        await Contact.create(
            [{"name": f"cc{i}", "country": country.id} for i in range(n)]
        )
        return country, n

    async def _loaded(self, country):
        """The country, on a page that has loaded its contacts."""
        Country = get_model("Country")
        return await Country.filter(id=country.id).prefetch_related("contacts").first()

    async def test_count_matches_reading_the_relation(self):
        country, n = await self._country_with_contacts()
        record = await self._loaded(country)

        self.assertEqual(record.count_of("contacts"), n)
        self.assertEqual(record.count_of("contacts"), len(record.contacts))

    async def test_counting_materialises_no_children(self):
        country, n = await self._country_with_contacts()
        record = await self._loaded(country)

        child_set, _index = record._set._relations["contacts"]
        self.assertTrue(
            all(cursor is None for cursor in child_set._cursors),
            "children were already built before the count — the test proves nothing",
        )

        self.assertEqual(record.count_of("contacts"), n)
        self.assertTrue(
            all(cursor is None for cursor in child_set._cursors),
            "count_of built child cursors — it is reading the relation, not the index",
        )

        # …and the slow path is what it is being compared against: reading the relation
        # DOES build them, which is the cost count_of exists to avoid.
        self.assertEqual(len(record.contacts), n)
        self.assertTrue(
            any(cursor is not None for cursor in child_set._cursors),
            "reading the relation built nothing — the comparison is not measuring anything",
        )

    async def test_an_unloaded_relation_refuses_rather_than_answering_zero(self):
        """A page that never fetched the children must not report that there are none.

        The ordinary read answers an unloaded collection with a proxy that measures as
        empty, so `len(record.children or [])` yields 0 on a page that simply did not
        prefetch. That is survivable when the value is being looked at; it is not when it
        is being STORED, which is what every caller of this does — a `*_count` field
        holding a silent 0 looks exactly like a real one.
        """
        from fullfinity.engine.columnar import RelationNotLoaded

        Country = get_model("Country")
        country, _n = await self._country_with_contacts()
        record = await Country.filter(id=country.id).first()

        self.assertNotIn("contacts", record._set._relations)
        with self.assertRaises(RelationNotLoaded):
            record.count_of("contacts")

    async def test_an_assigned_collection_outranks_the_loaded_index(self):
        """Children set in memory are the row's children, for counting as much as reading."""
        country, n = await self._country_with_contacts()
        record = await self._loaded(country)
        self.assertEqual(record.count_of("contacts"), n)

        record.contacts = list(record.contacts)[:2]
        self.assertEqual(record.count_of("contacts"), 2)

        record.contacts = []
        self.assertEqual(record.count_of("contacts"), 0)

    # ── filtering ───────────────────────────────────────────────────────────────────────
    # A filter is a Q over the children's own columns, evaluated by the same in-memory
    # evaluator every other in-memory Q goes through. It must agree with writing the
    # predicate out by hand — a fast path that quietly disagrees with the slow one is
    # worse than no fast path.

    async def test_a_filter_narrows_the_count_and_agrees_with_the_comprehension(self):
        country, n = await self._country_with_contacts(n=6)
        Contact = get_model("Contact")
        contacts = await Contact.filter(country=country.id).order_by("id ASC").all()
        for contact in list(contacts)[:2]:
            await contact.update(name=f"kept-{contact.id}")

        record = await self._loaded(country)

        self.assertEqual(record.count_of("contacts", Q(name__startswith="kept")), 2)
        self.assertEqual(
            record.count_of("contacts", Q(name__startswith="kept")),
            len([c for c in record.contacts if (c.name or "").startswith("kept")]),
        )
        self.assertEqual(record.count_of("contacts", Q(name__startswith="kept")) , 2)
        self.assertEqual(record.count_of("contacts"), n, "the unfiltered count moved")

    async def test_a_filter_counts_without_building_children(self):
        """The whole point survives filtering: testing a predicate reads a list slot per
        child, not a cursor per child."""
        country, _n = await self._country_with_contacts()
        record = await self._loaded(country)

        child_set, _index = record._set._relations["contacts"]
        self.assertTrue(all(cursor is None for cursor in child_set._cursors))

        record.count_of("contacts", Q(name__startswith="cc"))

        self.assertTrue(
            all(cursor is None for cursor in child_set._cursors),
            "filtering built child cursors — the predicate is reading records, not columns",
        )

    async def test_a_filter_may_test_a_foreign_key_without_a_join(self):
        """`Q(country=<id>)` names the relation; the value is already a column on the
        child (`country_id`), so the commonest filter shape needs nothing fetched."""
        country, n = await self._country_with_contacts()
        record = await self._loaded(country)

        self.assertEqual(record.count_of("contacts", Q(country=country.id)), n)
        self.assertEqual(record.count_of("contacts", Q(country=country.id + 12345)), 0)


class RelationSumTest(TestCase):
    """`sum_of` — the same contract as `count_of`, for a total.

    Unlike the count it is O(N) either way: every value has to be touched to add it up, so
    this is a constant-factor saving (~4x — floats instead of cursors), not an asymptotic
    one. The reason it exists is the failure mode, not the speed: the comprehension it
    replaces is invariably written `sum(x.f or 0 for x in (record.children or []))`, which
    answers 0.0 on a page that never fetched the relation. A silent zero total is
    indistinguishable from a real one.

    Run: ./fullfinity-server -c config.yaml test --module core -k RelationSum
    """

    async def _country_with_contacts(self, credits=(10, 20, 30)):
        Country = get_model("Country")
        Contact = get_model("Contact")
        country = await Country.create(name="Sumland", code="SM")
        await Contact.create(
            [
                {"name": f"sc{i}", "country": country.id, "latitude": float(amount)}
                for i, amount in enumerate(credits)
            ]
        )
        return country, sum(credits)

    async def _loaded(self, country):
        Country = get_model("Country")
        return await Country.filter(id=country.id).prefetch_related("contacts").first()

    async def test_sum_matches_the_comprehension(self):
        country, expected = await self._country_with_contacts()
        record = await self._loaded(country)

        self.assertEqual(await record.sum_of("contacts", "latitude"), expected)
        self.assertEqual(
            await record.sum_of("contacts", "latitude"),
            sum((c.latitude or 0) for c in record.contacts),
        )

    async def test_summing_materialises_no_children(self):
        country, expected = await self._country_with_contacts()
        record = await self._loaded(country)

        child_set, _index = record._set._relations["contacts"]
        self.assertTrue(
            all(cursor is None for cursor in child_set._cursors),
            "children were already built before the sum — the test proves nothing",
        )

        self.assertEqual(await record.sum_of("contacts", "latitude"), expected)
        self.assertTrue(
            all(cursor is None for cursor in child_set._cursors),
            "sum_of built child cursors — it is reading the relation, not the column",
        )

    async def test_an_unloaded_relation_refuses_rather_than_totalling_zero(self):
        """The reason this call exists. `sum(... or [])` reports 0.0 here."""
        from fullfinity.engine.columnar import RelationNotLoaded

        Country = get_model("Country")
        country, _expected = await self._country_with_contacts()
        record = await Country.filter(id=country.id).first()

        self.assertNotIn("contacts", record._set._relations)
        with self.assertRaises(RelationNotLoaded):
            await record.sum_of("contacts", "latitude")

    async def test_a_filter_narrows_the_total(self):
        country, _expected = await self._country_with_contacts(credits=(10, 20, 30))
        record = await self._loaded(country)

        self.assertEqual(
            await record.sum_of("contacts", "latitude", Q(latitude__gt=15)),
            50,
        )

    async def test_an_empty_relation_totals_zero(self):
        Country = get_model("Country")
        country = await Country.create(name="Nowhere", code="NW")
        record = await Country.filter(id=country.id).prefetch_related("contacts").first()
        self.assertEqual(await record.sum_of("contacts", "latitude"), 0)

    async def test_an_assigned_collection_outranks_the_loaded_index(self):
        """A document totalling lines it is holding — including ones not saved yet — is
        the case no aggregate can answer, because there is nothing in the database to
        group. The in-memory branch must agree with the column branch."""
        country, expected = await self._country_with_contacts()
        record = await self._loaded(country)
        self.assertEqual(await record.sum_of("contacts", "latitude"), expected)

        record.contacts = list(record.contacts)[:1]
        self.assertEqual(
            await record.sum_of("contacts", "latitude"),
            record.contacts[0].latitude,
        )

        record.contacts = []
        self.assertEqual(await record.sum_of("contacts", "latitude"), 0)
