# SPDX-License-Identifier: Apache-2.0
"""
A row with no value is answered once — by the database, the in-memory evaluator and the browser.

A NULL text column reads as "" and a NULL number as None. SQL saw a third thing, NULL, so the
evaluators disagreed on every comparison that could reach an empty value: `notes__isnull=True`
had three answers, and `Q(name="")`, `name__in=["", …]`, `code__lt="M"` and `qty__in=[None, 5]`
each matched a row in memory (and on screen) that the query dropped. The cases in
`q_empty_value_cases.json` hold the database and the in-memory evaluator to one answer; the
browser reads the same file (app/src/utils/formUtils.empty.test.js).
"""

import json
import os

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.q_expression_utils import _IN_MEMORY_LOOKUPS

_CASES = json.load(
    open(os.path.join(os.path.dirname(__file__), "q_empty_value_cases.json"), encoding="utf-8")
)["cases"]

# The column each `field` of the fixture lands in: Message.content is Text, Message.document a
# nullable Integer.
_COLUMN = {"text": "content", "number": "document"}


class TestEmptyValues(TestCase):
    async def _rows(self):
        Message = get_model("Message")
        rows = {}
        for field, stored in {(c["field"], json.dumps(c["stored"])) for c in _CASES}:
            value = json.loads(stored)
            vals = {"model": "Contact", "message_type": "Note"}
            if value is not None:
                vals[_COLUMN[field]] = value
            rows[(field, stored)] = (await Message.create(**vals))[0].id
        await Message.flush("Message")
        return rows

    async def test_a_null_column_holds_what_the_fixture_says(self):
        """The fixture is only meaningful if `stored: null` really is NULL and "" really is ""."""
        rows = await self._rows()
        raw = {
            r["id"]: r["content"]
            for r in await self.env.conn.fetch(
                "SELECT id, content FROM message WHERE id = ANY($1)", list(rows.values())
            )
        }
        self.assertIsNone(raw[rows[("text", "null")]])
        self.assertEqual(raw[rows[("text", '""')]], "")

    async def test_the_database_answers_every_case(self):
        Message = get_model("Message")
        rows = await self._rows()
        wrong = []
        for case in _CASES:
            row = rows[(case["field"], json.dumps(case["stored"]))]
            key = f"{_COLUMN[case['field']]}__{case['lookup']}"
            for spelling, q in (("Q", Q(**{key: case["value"]})), ("kwargs", None)):
                qs = Message.filter(Q(id=row) & q) if q is not None else Message.filter(id=row, **{key: case["value"]})
                got = bool(await qs.count())
                if got != case["match"]:
                    wrong.append((spelling, case))
        self.assertEqual(wrong, [])

    async def test_the_in_memory_evaluator_answers_every_case(self):
        wrong = []
        for case in _CASES:
            stored = case["stored"]
            read = ("" if stored is None else stored) if case["field"] == "text" else stored
            if bool(_IN_MEMORY_LOOKUPS[case["lookup"]](read, case["value"])) != case["match"]:
                wrong.append(case)
        self.assertEqual(wrong, [])

    async def test_a_negated_condition_is_the_exact_complement(self):
        Message = get_model("Message")
        rows = await self._rows()
        wrong = []
        for case in _CASES:
            row = rows[(case["field"], json.dumps(case["stored"]))]
            q = ~Q(**{f"{_COLUMN[case['field']]}__{case['lookup']}": case["value"]})
            if bool(await Message.filter(Q(id=row) & q).count()) == case["match"]:
                wrong.append(case)
        self.assertEqual(wrong, [])
