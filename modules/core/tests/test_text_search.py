# SPDX-License-Identifier: Apache-2.0
"""
Word search — the `__search` lookup and `searchable=True` fields (engine/text_search.py).

One meaning, three evaluators: the database, the in-memory evaluator and the browser. The
shared cases in `text_search_cases.json` hold all three to it (the browser in
app/src/utils/formUtils.search.test.js). Then: the lookup through every ORM path, and the
index — that a searchable field gets one and that the query the ORM compiles is served by it.
"""

import json
import os
import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine import text_search
from fullfinity.engine.Q import Q

_CASES = json.load(
    open(os.path.join(os.path.dirname(__file__), "text_search_cases.json"), encoding="utf-8")
)["cases"]


class TestSharedCases(TestCase):
    async def test_the_database_answers_every_shared_case(self):
        wrong = []
        for case in _CASES:
            got = await self.env.conn.fetchval(
                f"SELECT {text_search.predicate_sql('$1::text', '$2')}",
                case["value"], text_search.query_value(case["term"]),
            )
            if bool(got) != case["match"]:
                wrong.append(case)
        self.assertEqual(wrong, [])

    async def test_the_in_memory_evaluator_answers_every_shared_case(self):
        from fullfinity.engine.q_expression_utils import _IN_MEMORY_LOOKUPS

        wrong = [c for c in _CASES if _IN_MEMORY_LOOKUPS["search"](c["value"], c["term"]) != c["match"]]
        self.assertEqual(wrong, [])

    async def test_a_term_can_never_carry_query_syntax(self):
        for term in ["a & b", "x | y", "!z", "a:*", "'quoted'", "back\\slash", "(paren)"]:
            value = text_search.query_value(term)
            # Every lexeme is quoted and contains no separator, so the cast always parses.
            await self.env.conn.fetchval("SELECT $1::tsquery", value)
            self.assertNotIn("|", value)
            self.assertNotIn("!", value)


class TestSearchLookup(TestCase):
    async def _messages(self, *contents):
        Message = get_model("Message")
        tag = uuid.uuid4().hex[:8]
        rows = [
            (await Message.create(content=c, model="Contact", document=1, message_type="Note"))[0]
            for c in contents
        ]
        return tag, rows

    async def test_words_match_from_their_start_in_any_order(self):
        Message = get_model("Message")
        _, (late, other) = await self._messages(
            "<p>The <b>Delivery</b> truck is late</p>", "<p>Delivered on time</p>"
        )
        ids = {m.id for m in [late, other]}
        found = {m.id for m in await Message.filter(content__search="tru deliv").all() if m.id in ids}
        self.assertEqual(found, {late.id})
        found = {m.id for m in await Message.filter(Q(content__search="deliv")).all() if m.id in ids}
        self.assertEqual(found, {late.id, other.id})

    async def test_markup_is_not_text(self):
        Message = get_model("Message")
        _, (msg,) = await self._messages('<p>Ask <span data-mention="" data-id="7">@Priya</span></p>')
        self.assertTrue(await Message.filter(id=msg.id, content__search="priya").count())
        self.assertFalse(await Message.filter(id=msg.id, content__search="mention").count())
        self.assertFalse(await Message.filter(id=msg.id, content__search="span").count())

    async def test_negation_and_a_to_many_path(self):
        Channel = get_model("Channel")
        Message = get_model("Message")
        channel = (await Channel.create(name=f"srch-{uuid.uuid4().hex[:6]}"))[0]
        word = f"quokka{uuid.uuid4().hex[:6]}"
        msg = (await Message.create(content=f"a {word} sighting", channel=channel.id))[0]
        self.assertEqual(
            [c.id for c in await Channel.filter(messages__content__search=word[:8]).all()], [channel.id]
        )
        self.assertFalse(
            await Message.filter(Q(id=msg.id) & ~Q(content__search=word)).count()
        )

    async def test_a_term_with_no_words_matches_nothing(self):
        Message = get_model("Message")
        _, (msg,) = await self._messages("anything at all")
        self.assertFalse(await Message.filter(id=msg.id, content__search="!!! ...").count())


class TestSearchIndex(TestCase):
    async def test_a_searchable_field_has_its_index(self):
        table = self.env.model_registry["Message"]["_table_name"]
        self.assertTrue(self.env.model_registry["Message"]["fields"]["content"]["searchable"])
        row = await self.env.conn.fetchrow(
            "SELECT indexdef FROM pg_indexes WHERE indexname = $1",
            text_search.index_name(table, "content"),
        )
        self.assertIsNotNone(row, "Message.content is searchable but has no search index")
        self.assertIn("USING gin", row["indexdef"])

    async def test_the_orm_query_is_served_by_the_index(self):
        """Not a sequential scan of every message: the predicate the ORM compiles must be the
        exact expression the index was built over, or Postgres silently ignores the index.

        The table is tiny in a test, where a scan is genuinely cheaper, so scans are disabled
        for the EXPLAIN — what is asked is whether the index CAN serve the query at all."""
        Message = get_model("Message")
        sql, params = Message.filter(content__search="deliv").build_query()
        table = self.env.model_registry["Message"]["_table_name"]
        await self.env.conn.execute("SET enable_seqscan = off")
        try:
            plan = "\n".join(r[0] for r in await self.env.conn.fetch(f"EXPLAIN {sql}", *params))
        finally:
            await self.env.conn.execute("RESET enable_seqscan")
        self.assertIn(text_search.index_name(table, "content"), plan)


class TestSearchableDeclaration(TestCase):
    async def test_only_a_stored_readable_text_column_can_be_searchable(self):
        from fullfinity.engine.fields import Char, Encrypted, Text
        from fullfinity.engine.exceptions import ORMError

        self.assertTrue(Text(searchable=True).searchable)
        self.assertTrue(Char(searchable=True).searchable)
        self.assertFalse(Text().searchable)
        with self.assertRaises(ORMError):
            Encrypted(searchable=True)
        with self.assertRaises(ORMError):
            Text(searchable=True, store=False, calculate="calc_x")
        with self.assertRaises(ORMError):
            Char(searchable=True, company_scoped=True)
