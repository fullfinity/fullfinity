# SPDX-License-Identifier: Apache-2.0
"""`searchable=True`: a full-text index over exactly what `__search` compiles to.

The lookup works on any text field; the flag adds the index. So the test is both halves:
`body` (searchable) and `note` (not) answer the same search identically, and only `body` has
an index that the query the ORM compiles is actually served by.

Run with:
    ./fullfinity-server -c config.yaml test --module orm_selftest -k Searchable
"""

from fullfinity.engine.base import get_model
from fullfinity.engine import text_search
from fullfinity.engine.testing import TestCase


class TestSearchable(TestCase):
    async def test_the_lookup_answers_the_same_with_or_without_the_index(self):
        Model = get_model("OrmSearchable")
        hit = (await Model.create(body="<p>The delivery truck</p>", note="<p>The delivery truck</p>"))[0]
        miss = (await Model.create(body="a delivery van", note="a delivery van"))[0]
        ids = {hit.id, miss.id}
        for field in ("body", "note"):
            found = {r.id for r in await Model.filter(**{f"{field}__search": "deliv tru"}).all()} & ids
            self.assertEqual(found, {hit.id}, field)

    async def test_only_the_searchable_field_is_indexed_and_the_index_serves_the_query(self):
        Model = get_model("OrmSearchable")
        table = self.env.model_registry["OrmSearchable"]["_table_name"]
        names = {
            r["indexname"]
            for r in await self.env.conn.fetch("SELECT indexname FROM pg_indexes WHERE tablename = $1", table)
        }
        self.assertIn(text_search.index_name(table, "body"), names)
        self.assertNotIn(text_search.index_name(table, "note"), names)

        sql, params = Model.filter(body__search="deliv").build_query()
        await self.env.conn.execute("SET enable_seqscan = off")
        try:
            plan = "\n".join(r[0] for r in await self.env.conn.fetch(f"EXPLAIN {sql}", *params))
        finally:
            await self.env.conn.execute("RESET enable_seqscan")
        self.assertIn(text_search.index_name(table, "body"), plan)
