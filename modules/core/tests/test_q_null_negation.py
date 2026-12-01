# SPDX-License-Identifier: Apache-2.0
"""
A negative condition holds for a row with no value — in the database as everywhere else.

"Stage is not Won" includes a lead with no stage. The in-memory evaluator and the browser
always answered that way; SQL's three-valued logic made the database alone answer NULL
(never true) for `!=`, `NOT IN`, `NOT LIKE` and `NOT (…)`, so one rule admitted a row on
screen and dropped it from the query — silently, with nothing raised. This holds the database
to the in-memory answer for every negative spelling, on rows that have and lack a value.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.q_expression_utils import evaluate_parsed_q, q_object_to_parsed


class TestNegationIncludesEmptyValues(TestCase):
    async def test_the_database_agrees_with_the_in_memory_evaluator(self):
        Contact = get_model("Contact")
        tag = uuid.uuid4().hex[:8]
        empty = (await Contact.create(name=f"Empty {tag}"))[0]
        full = (await Contact.create(name=f"Full {tag}", email=f"b{tag}@x.com", parent=empty.id))[0]
        email = f"b{tag}@x.com"
        rows = {r.id: r for r in await Contact.filter(id__in=[empty.id, full.id]).all()}

        cases = [
            Q(email__neq=email),
            Q(email__ne=email),
            ~Q(email=email),
            Q(email__ncontains="b"),
            Q(email__nicontains="B"),
            Q(email__nstartswith="b"),
            Q(email__nendswith=".com"),
            Q(email__niexact=email.upper()),
            Q(email__nin=[email]),
            Q(parent__neq=empty.id),
            Q(parent__nin=[empty.id]),
            ~Q(parent=empty.id),
            ~Q(parent__gte=empty.id),
            ~(Q(email__icontains="b") & Q(parent__isnull=False)),
        ]
        wrong = []
        for q in cases:
            in_db = {
                r.id for r in await Contact.filter(Q(id__in=[empty.id, full.id]) & q).all()
            }
            parsed = q_object_to_parsed(q)
            in_memory = {
                rid for rid, r in rows.items()
                if evaluate_parsed_q(parsed, lambda key, r=r: {"email": r.email, "parent": r.parent_id}[key])
            }
            if in_db != in_memory:
                wrong.append((repr(q.conditions), q.negated, sorted(in_db), sorted(in_memory)))
        self.assertEqual(wrong, [])
        # The point of the change, stated plainly: a row with no email does not equal one.
        self.assertEqual(
            {r.id for r in await Contact.filter(Q(id__in=[empty.id, full.id]) & Q(email__neq=email)).all()},
            {empty.id},
        )

    async def test_exclude_keeps_rows_with_no_value(self):
        Contact = get_model("Contact")
        tag = uuid.uuid4().hex[:8]
        empty = (await Contact.create(name=f"Empty {tag}"))[0]
        full = (await Contact.create(name=f"Full {tag}", email=f"x{tag}@x.com"))[0]
        found = {
            r.id for r in await Contact.filter(id__in=[empty.id, full.id]).exclude(email=f"x{tag}@x.com").all()
        }
        self.assertEqual(found, {empty.id})
