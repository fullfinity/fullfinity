# SPDX-License-Identifier: Apache-2.0
"""Keyword conditions in one `filter()` call ARE the `&` of their `Q` forms.

`User.filter(id=X, groups__identifier="core_internal")` once returned nothing for a user in
that group while `User.filter(Q(id=X) & Q(groups__identifier="core_internal"))` found them —
the keyword form had its own SQL compiler beside the Q one, and the two drifted with nothing
raised. Every shape here is asked both ways and the ids must agree (and be the expected ones,
so the two cannot agree on a wrong answer).

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k filter_kwargs
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase


class FilterKwargsEqualQTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Hub, Spoke, Tag = get_model("OrmHub"), get_model("OrmSpoke"), get_model("OrmTag")
        self.red, self.blue, self.green = await Tag.create(
            [{"name": "kwq-red"}, {"name": "kwq-blue"}, {"name": "kwq-green"}]
        )
        self.a, self.b, self.c, self.d = await Hub.create([
            {"name": "kwq-A", "reference": "r1"},
            {"name": "kwq-B", "reference": "r2"},
            {"name": "kwq-C", "reference": "r1"},
            {"name": "kwq-D"},
        ])
        await self.a.update(tags=[["link", [self.red.id, self.blue.id]]])
        await self.b.update(tags=[["link", [self.blue.id]]])
        await self.c.update(tags=[["link", [self.green.id]]])
        await Spoke.create([
            {"name": "kwq-s1", "hub": self.a.id},
            {"name": "kwq-s2", "hub": self.a.id},
            {"name": "kwq-s1", "hub": self.b.id},
            {"name": "kwq-s3", "hub": self.c.id},
        ])
        self.mine = [self.a.id, self.b.id, self.c.id, self.d.id]

    async def _ids(self, qs):
        return sorted(r.id for r in await qs.all())

    async def _agree(self, conditions, expected):
        """`filter(**conditions)` and `filter(Q(k=v) & …)` answer the same, and correctly."""
        Hub = get_model("OrmHub")
        # Scoped to this test's hubs, by a second id condition when the shape has its own.
        scope = {"id__in": self.mine} if "id__in" not in conditions else {"id__nin": [0]}
        kwargs_ids = await self._ids(Hub.filter(**scope, **conditions))
        q = Q(**scope)
        for key, value in conditions.items():
            q = q & Q(**{key: value})
        q_ids = await self._ids(Hub.filter(q))
        want = sorted(h.id for h in expected)
        self.assertEqual(kwargs_ids, q_ids, f"kwargs and Q forms disagree for {conditions!r}")
        self.assertEqual(kwargs_ids, want, f"wrong answer for {conditions!r}")
        # The single-Q spelling with several keywords is the same question again.
        self.assertEqual(await self._ids(Hub.filter(Q(**scope, **conditions))), want)

    async def test_plain_and_many_to_many(self):
        await self._agree({"id": self.a.id, "tags__name": "kwq-red"}, [self.a])
        await self._agree({"id": self.b.id, "tags__name": "kwq-blue"}, [self.b])
        await self._agree({"id": self.b.id, "tags__name": "kwq-red"}, [])
        await self._agree({"reference": "r1", "tags__name": "kwq-green"}, [self.c])
        await self._agree({"tags": self.blue.id, "reference": "r2"}, [self.b])

    async def test_plain_and_one_to_many(self):
        await self._agree({"id": self.b.id, "spokes__name": "kwq-s1"}, [self.b])
        await self._agree({"reference": "r1", "spokes__name": "kwq-s1"}, [self.a])
        await self._agree({"name": "kwq-C", "spokes__name__icontains": "s3"}, [self.c])

    async def test_two_to_many_paths(self):
        await self._agree({"tags__name": "kwq-blue", "spokes__name": "kwq-s1"}, [self.a, self.b])
        await self._agree({"tags__name": "kwq-red", "spokes__name": "kwq-s2"}, [self.a])
        await self._agree({"tags__name": "kwq-green", "spokes__name": "kwq-s1"}, [])

    async def test_negated_lookups(self):
        await self._agree({"reference__ne": "r1", "tags__name": "kwq-blue"}, [self.b])
        await self._agree({"id__ne": self.a.id, "spokes__name": "kwq-s1"}, [self.b])
        await self._agree({"name__nin": ["kwq-A"], "tags__name": "kwq-blue"}, [self.b])

    async def test_in_lookups(self):
        await self._agree({"tags__name__in": ["kwq-red", "kwq-green"]}, [self.a, self.c])
        await self._agree({"id__in": [self.a.id, self.b.id], "tags__in": [self.blue.id]}, [self.a, self.b])
        await self._agree({"reference__in": ["r1"], "spokes__name__in": ["kwq-s3"]}, [self.c])
        await self._agree({"tags__id__in": [self.green.id], "id": self.c.id}, [self.c])

    async def test_chained_filters_are_the_and_too(self):
        Hub = get_model("OrmHub")
        chained = Hub.filter(id__in=self.mine).filter(id=self.a.id).filter(tags__name="kwq-red")
        both = Hub.filter(Q(id__in=self.mine) & Q(id=self.a.id) & Q(tags__name="kwq-red"))
        self.assertEqual(await self._ids(chained), [self.a.id])
        self.assertEqual(await self._ids(both), [self.a.id])
        mixed = Hub.filter(Q(tags__name="kwq-blue"), id__in=self.mine).filter(spokes__name="kwq-s1")
        self.assertEqual(await self._ids(mixed), sorted([self.a.id, self.b.id]))

    async def test_user_in_group_by_identifier(self):
        """The reported shape, on the real models. The join model's audit columns
        (`created_by`) also point at User, and the keyword compiler joined through the first
        of them — answering "who created a membership" instead of "who is a member"."""
        User = get_model("User")
        user = await self.role_user("core_internal")
        kw = await User.filter(id=user.id, groups__identifier="core_internal").first()
        viaq = await User.filter(Q(id=user.id) & Q(groups__identifier="core_internal")).first()
        self.assertIsNotNone(viaq)
        self.assertIsNotNone(kw, "the keyword form must find the user the Q form finds")
        self.assertEqual(kw.id, viaq.id)
        self.assertTrue(await User.filter(id=user.id, groups__identifier="core_internal").exists())
        # And a user who only CREATED membership rows is not thereby a member.
        creators = {u.id for u in await User.filter(groups__identifier="core_portal").all()}
        members = {u.id for u in await User.filter(Q(groups__identifier="core_portal")).all()}
        self.assertEqual(creators, members)
