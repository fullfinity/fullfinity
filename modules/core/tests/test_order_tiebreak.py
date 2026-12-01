# SPDX-License-Identifier: Apache-2.0
"""Pin: an ordered record query breaks ties on the primary key — oldest row first.

A sort key that ties (`sequence`, a date, a flag) used to leave the order to PostgreSQL's
physical row order, which changes whenever a tied row is UPDATEd (the new tuple version
lands after its neighbours). So `.first()` answered according to what an install happened
to write: on a full install the accounting tests' `Journal.filter(type="Bank").first()`
returned a demo subsidiary's journal (both Bank journals sit at sequence 3) and every bank
statement was refused as cross-company. The fix is in the query builder, not in each
caller, because every hand-written `order_by("sequence")` was another copy of the bug.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import elevate


class OrderTieBreakTest(TestCase):
    async def _tied_pair(self):
        """Two contacts that tie on the sort key, with the OLDER row physically moved
        behind the newer one — the state an install's writes leave behind."""
        Contact = get_model("Contact")
        older = await Contact.create(name="zz_tie_older", is_customer=True)
        newer = await Contact.create(name="zz_tie_newer", is_customer=True)
        table = self.env.model_registry["Contact"]["_table_name"]
        # A no-op UPDATE writes a new tuple version for the older row, after the newer one.
        await self.env.conn.execute(f"UPDATE {table} SET name = name WHERE id = $1", older.id)
        return Contact, older, newer

    def _tied(self, Contact):
        return Contact.filter(name__startswith="zz_tie_").order_by("is_customer ASC")

    async def test_first_of_a_tie_is_the_oldest_row(self):
        with elevate():
            Contact, older, _newer = await self._tied_pair()
            self.assertEqual((await self._tied(Contact).first()).id, older.id)

    async def test_last_of_a_tie_is_the_newest_row(self):
        """last() mirrors first() — it reverses the tie-breaker too."""
        with elevate():
            Contact, _older, newer = await self._tied_pair()
            self.assertEqual((await self._tied(Contact).last()).id, newer.id)

    async def test_full_ordering_is_by_id_within_a_tie(self):
        with elevate():
            Contact, older, newer = await self._tied_pair()
            rows = await self._tied(Contact).all()
            self.assertEqual([r.id for r in rows], [older.id, newer.id])

    async def test_model_default_order_also_breaks_ties(self):
        """No explicit order_by: the model's `_order_by` (UiMenu: `sequence ASC`, which ties
        constantly) gets the tie-breaker as well."""
        with elevate():
            UiMenu = get_model("UiMenu")
            sql, _ = UiMenu.filter(name__startswith="zz_tie_").build_query()
            table = self.env.model_registry["UiMenu"]["_table_name"]
            self.assertIn(f"{table}.id ASC", sql.split("ORDER BY", 1)[1])

    async def test_values_query_gets_no_tie_breaker(self):
        """A values() query keeps its own ordering: under plain DISTINCT every ORDER BY
        expression joins the select list, and an `id` column would defeat the dedup."""
        with elevate():
            Contact = get_model("Contact")
            sql, _ = Contact.filter(name__startswith="zz_tie_").order_by("name ASC").values("name").build_query()
            table = self.env.model_registry["Contact"]["_table_name"]
            self.assertNotIn(f"{table}.id ASC", sql)
