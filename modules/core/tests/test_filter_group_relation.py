# SPDX-License-Identifier: Apache-2.0
"""
Tests for the Python FilterGroup evaluator (engine/filter_utils.py) on relation
collections — the automation / approval / marketing surface.

A ManyToMany `is / is not` is set membership ("is any of" / "is none of") and
`contains / does not contain` is a name substring over the collection. These pin
that the evaluator agrees with the browse-panel builder's relation semantics.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module core -k test_fgrel
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.filter_utils import evaluate_filter_group
from fullfinity.engine.base import get_model


def _cond(field, operator, value):
    return {"type": "condition", "field": field, "operator": operator, "value": value}


class TestFilterGroupRelation(TestCase):
    async def setUp(self):
        Contact = get_model("Contact")
        ContactCategory = get_model("ContactCategory")

        self.vip = await ContactCategory.create(name="VIP")
        self.urgent = await ContactCategory.create(name="Urgent")

        self.a = await Contact.create(
            name="Fg A", entity_type="Company",
            categories=[["link", [self.vip.id, self.urgent.id]]],
        )
        self.b = await Contact.create(
            name="Fg B", entity_type="Company",
            categories=[["link", self.urgent.id]],
        )
        self.c = await Contact.create(name="Fg C", entity_type="Company")

    async def _match(self, cond, record):
        return await evaluate_filter_group(
            {"type": "group", "match": "ALL", "conditions": [cond]}, record
        )

    async def test_fgrel_is_any_of(self):
        cond = _cond("categories", "equals", ["VIP"])
        self.assertTrue(await self._match(cond, self.a))    # has VIP
        self.assertFalse(await self._match(cond, self.b))   # only Urgent
        self.assertFalse(await self._match(cond, self.c))   # empty

    async def test_fgrel_is_none_of(self):
        cond = _cond("categories", "not equals", ["VIP"])
        self.assertFalse(await self._match(cond, self.a))   # has VIP → excluded
        self.assertTrue(await self._match(cond, self.b))    # only Urgent
        self.assertTrue(await self._match(cond, self.c))    # empty → none of VIP

    async def test_fgrel_is_by_id(self):
        # The automation builder stores a single record id (not a name).
        cond = _cond("categories", "equals", self.vip.id)
        self.assertTrue(await self._match(cond, self.a))    # has VIP id
        self.assertFalse(await self._match(cond, self.b))   # only Urgent
        self.assertFalse(await self._match(cond, self.c))   # empty
        ncond = _cond("categories", "not equals", self.vip.id)
        self.assertFalse(await self._match(ncond, self.a))
        self.assertTrue(await self._match(ncond, self.b))

    async def test_fgrel_is_any_of_multi(self):
        cond = _cond("categories", "equals", ["VIP", "Urgent"])
        self.assertTrue(await self._match(cond, self.a))
        self.assertTrue(await self._match(cond, self.b))
        self.assertFalse(await self._match(cond, self.c))

    async def test_fgrel_contains(self):
        cond = _cond("categories", "contains", "vip")   # case-insensitive substring
        self.assertTrue(await self._match(cond, self.a))
        self.assertFalse(await self._match(cond, self.b))

    async def test_fgrel_does_not_contain(self):
        cond = _cond("categories", "does not contain", "VIP")
        self.assertFalse(await self._match(cond, self.a))
        self.assertTrue(await self._match(cond, self.b))
        self.assertTrue(await self._match(cond, self.c))

    async def test_fgrel_is_empty(self):
        empty = _cond("categories", "is empty", "")
        not_empty = _cond("categories", "is not empty", "")
        self.assertTrue(await self._match(empty, self.c))
        self.assertFalse(await self._match(empty, self.a))
        self.assertTrue(await self._match(not_empty, self.a))
        self.assertFalse(await self._match(not_empty, self.c))
