# SPDX-License-Identifier: Apache-2.0
"""A child is hidden wherever the record it belongs to is hidden — however it belongs.

Read isolation keyed on a STORED `company` column and nothing else. Two shapes slipped
through, silently, for every model built that way:
- a DERIVED company (`related_field="hub__company"`, `store=False`) — the shape most
  document lines use — was skipped outright, so sale order lines were readable across
  companies while their orders were not;
- a model with NO company (payslip lines, signers, POS sale lines, …) was never scoped.

`company_scope_sql` is now the one answer for all three shapes, and a model needs no
declaration to be covered: rows that cascade with a company-owned record follow it.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k company_isolation_of_children
"""
import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ChildrenFollowTheirOwnersCompany(TestCase):
    async def setUp(self):
        sfx = uuid.uuid4().hex[:6]
        Company = get_model("Company")
        self.a = (await Company.create(name=f"ISO A {sfx}"))[0].id
        self.b = (await Company.create(name=f"ISO B {sfx}"))[0].id
        Hub = get_model("OrmHub")
        self.hub_a = (await Hub.create(name=f"Hub A {sfx}", company=self.a))[0]
        self.hub_b = (await Hub.create(name=f"Hub B {sfx}", company=self.b))[0]
        self.hub_shared = (await Hub.create(name=f"Hub shared {sfx}"))[0]

    async def _as_selection(self, *company_ids):
        """Read as a user who selected exactly `company_ids` in the switcher."""
        env = type(self).env
        previous = env.active_company_ids
        env.active_company_ids = list(company_ids)
        return previous

    async def _visible(self, model, **filters):
        env = type(self).env
        previous = await self._as_selection(self.a)
        try:
            return await get_model(model).filter(**filters).count()
        finally:
            env.active_company_ids = previous

    async def test_a_derived_unstored_company_is_isolated(self):
        Leaf = get_model("OrmLeaf")
        await Leaf.create(name="leaf of A", hub=self.hub_a.id)
        await Leaf.create(name="leaf of B", hub=self.hub_b.id)
        self.assertEqual(await self._visible("OrmLeaf", hub=self.hub_a.id), 1)
        self.assertEqual(
            await self._visible("OrmLeaf", hub=self.hub_b.id), 0,
            "a line whose company is derived (not stored) was readable from another company",
        )

    async def test_a_child_with_no_company_follows_its_owner(self):
        Attachment = get_model("OrmAttachment")
        await Attachment.create(name="att of A", hub=self.hub_a.id)
        await Attachment.create(name="att of B", hub=self.hub_b.id)
        await Attachment.create(name="att of nobody")
        self.assertEqual(await self._visible("OrmAttachment", hub=self.hub_a.id), 1)
        self.assertEqual(
            await self._visible("OrmAttachment", hub=self.hub_b.id), 0,
            "a row with no company of its own was readable although its owner was not",
        )
        self.assertEqual(
            await self._visible("OrmAttachment", name="att of nobody"), 1,
            "a row that belongs to no record is shared, as a blank company is",
        )

    async def test_a_shared_owner_keeps_its_children_shared(self):
        await get_model("OrmLeaf").create(name="shared leaf", hub=self.hub_shared.id)
        self.assertEqual(await self._visible("OrmLeaf", hub=self.hub_shared.id), 1)

    async def test_a_row_owned_by_two_records_needs_both(self):
        Link = get_model("OrmLink")
        await Link.create(name="A-A", left=self.hub_a.id, right=self.hub_a.id)
        await Link.create(name="A-B", left=self.hub_a.id, right=self.hub_b.id)
        await Link.create(name="A-shared", left=self.hub_a.id, right=self.hub_shared.id)
        self.assertEqual(await self._visible("OrmLink", name="A-A"), 1)
        self.assertEqual(await self._visible("OrmLink", name="A-shared"), 1)
        self.assertEqual(
            await self._visible("OrmLink", name="A-B"), 0,
            "a link touching another company's record is that company's data too",
        )

    async def test_both_companies_selected_sees_both(self):
        Leaf = get_model("OrmLeaf")
        await Leaf.create(name="both A", hub=self.hub_a.id)
        await Leaf.create(name="both B", hub=self.hub_b.id)
        env = type(self).env
        previous = await self._as_selection(self.a, self.b)
        try:
            self.assertEqual(await Leaf.filter(name__in=["both A", "both B"]).count(), 2)
        finally:
            env.active_company_ids = previous
