# SPDX-License-Identifier: Apache-2.0
"""Numbering is DERIVED from the documents, not from a stored counter.

A counter is a second opinion about which numbers have been used, and it can be wrong.
Anything that writes a document number without going through it — a data import, a
restore that brings rows back, an API client carrying its own numbering — leaves it
behind, and then every document minted afterwards collides with one that already exists.
The failure is permanent: the save fails, and fails again, until an administrator finds
and edits the counter.

Nothing here holds an opinion. The highest number already issued in a scope IS what has
been used, so an order arriving as SO-2026-00500 simply means the next one is 00501.
"""

import uuid
from datetime import date

from fullfinity.engine.base import elevate, get_model

from fullfinity.modules.sales.tests.test_sales import SalesTestBase


class TestDerivedNumbering(SalesTestBase):
    async def _order(self, **vals):
        SaleOrder = get_model("SaleOrder")
        base = {"contact": self.customer.id, "company": self.company_a.id}
        base.update(vals)
        return (await SaleOrder.create(**base))[0]

    def _counter_of(self, name):
        return int(name.rsplit("-", 1)[-1])

    async def test_an_imported_number_moves_the_series_on(self):
        """The case a counter cannot survive: a row written with its own number."""
        with elevate():
            first = await self._order()
            imported_number = f"{first.name.rsplit('-', 1)[0]}-0{self._counter_of(first.name) + 500}"
            await self._order(name=imported_number)

            nxt = await self._order()

        self.assertEqual(
            self._counter_of(nxt.name), self._counter_of(imported_number) + 1,
            "numbering ignored a document that was written with its own number",
        )

    async def test_numbering_runs_per_company(self):
        """Each company counts its own, so two may hold the same number."""
        with elevate():
            a = await self._order(company=self.company_a.id)
            b = await self._order(company=self.company_b.id)

        self.assertEqual(
            a.name.rsplit("-", 1)[0], b.name.rsplit("-", 1)[0],
            "the two companies are not using the same format",
        )
        # B's series is its own — it does not continue A's.
        self.assertLessEqual(self._counter_of(b.name), self._counter_of(a.name))

    async def test_consecutive_orders_do_not_reuse_a_number(self):
        with elevate():
            names = [(await self._order()).name for _ in range(3)]
        self.assertEqual(len(set(names)), 3, f"a number was issued twice: {names}")
        counters = [self._counter_of(n) for n in names]
        self.assertEqual(counters, sorted(counters), "numbering went backwards")

    async def test_padding_is_not_confused_by_string_order(self):
        """`SO-2026-9` sorts above `SO-2026-00010` as text, so the highest NAME is not
        the highest NUMBER once the padding is exceeded."""
        with elevate():
            first = await self._order()
            prefix = first.name.rsplit("-", 1)[0]
            await self._order(name=f"{prefix}-9")
            await self._order(name=f"{prefix}-00010")
            nxt = await self._order()

        self.assertEqual(
            self._counter_of(nxt.name), 11,
            "numbering followed string order instead of numeric order",
        )

    async def test_a_bulk_create_does_not_reuse_one_number(self):
        """Derivation reads the highest number that EXISTS — so a create writing several
        rows at once must count the ones it is issuing, not just the ones on disk. Without
        that, every order in the batch takes the same number."""
        SaleOrder = get_model("SaleOrder")
        with elevate():
            made = await SaleOrder.create([
                {"contact": self.customer.id, "company": self.company_a.id},
                {"contact": self.customer.id, "company": self.company_a.id},
                {"contact": self.customer.id, "company": self.company_a.id},
            ])
            names = [o.name for o in made]

        self.assertEqual(
            len(set(names)), 3, f"the batch reused a number: {names}"
        )

    async def test_numbering_reads_past_a_record_rule(self):
        """A sales user sees only their OWN orders. Numbering must not.

        `sale_order_own_orders_rule` narrows a `sales_user_group` member to
        `Q(user__id__eq=uid)`. Deriving the next number as that user therefore reads
        their highest rather than the company's — so the first order any second
        salesperson creates is handed a number a colleague already holds, and the
        unique constraint rejects it. Every other test here runs elevated, which is
        exactly why this was invisible.
        """
        SaleOrder = get_model("SaleOrder")
        actor = await self.role_user("sales_user_group")
        company_id = actor.default_company_id

        with elevate():
            # Owned by the ambient admin — a row the acting salesperson cannot see.
            theirs = (await SaleOrder.create(
                contact=self.customer.id, company=company_id
            ))[0]

        async with self.act_as_role("sales_user_group"):
            mine = (await SaleOrder.create(
                contact=self.customer.id, company=company_id
            ))[0]

        self.assertEqual(
            theirs.name.rsplit("-", 1)[0], mine.name.rsplit("-", 1)[0],
            "the two orders are not on the same series, so the check proves nothing",
        )
        self.assertGreater(
            self._counter_of(mine.name), self._counter_of(theirs.name),
            "numbering only counted the orders this user is allowed to see",
        )
