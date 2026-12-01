# SPDX-License-Identifier: Apache-2.0
"""`record.quantity or 0` on a number that cannot be blank is reported (engine/number_guard_gate).

A number reads 0 until someone says otherwise; only `nullable=True` makes blank a value. The
guard therefore says something false about the field, and once 1,067 of them had been
written the few that ARE needed — on a nullable override — read like every other. The gate
reports the dead ones, and the tree carries none.
"""

import os

from fullfinity.engine.number_guard_gate import check_dead_number_guards, iter_dead_number_guards
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import gate_field_registry

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

REGISTRY = {
    "Line": {
        "quantity": {"type": "Float", "nullable": False},
        "lead_time": {"type": "Integer", "nullable": True},
        "partner": {"type": "ManyToOne", "nullable": False},
    },
    "Other": {"quantity": {"type": "Float", "nullable": False}, "sequence": {"type": "Integer"}},
    "Third": {"sequence": {"type": "ManyToOne"}},
}


def _lines(source):
    return [g[0] for g in iter_dead_number_guards(source, REGISTRY)]


class NumberGuardJudgementTest(TestCase):
    async def test_a_never_blank_number_is_reported(self):
        self.assertEqual(_lines("x = line.quantity or 0\ny = line.quantity or 0.0\n"), [1, 2])

    async def test_a_nullable_number_keeps_its_guard(self):
        # Blank is a fact here — a variant inheriting the product's value — so the guard is
        # the only thing standing between "not set" and "zero".
        self.assertEqual(_lines("x = line.lead_time or 0\n"), [])

    async def test_a_name_that_is_not_a_number_everywhere_is_left_alone(self):
        # `sequence` is a number on one model and a relation on another: the object could be
        # either, so the name proves nothing.
        self.assertEqual(_lines("x = rec.sequence or 0\n"), [])

    async def test_self_is_judged_against_its_own_model(self):
        source = (
            "class Line(Model):\n"
            "    def f(self):\n"
            "        return (self.quantity or 0) + (self.lead_time or 0)\n"
        )
        self.assertEqual(_lines(source), [3])

    async def test_what_is_not_a_record_attribute_is_never_judged(self):
        source = "a = vals.get('quantity') or 0\nb = quantity or 0\nc = row['quantity'] or 0\n"
        self.assertEqual(_lines(source), [])

    async def test_an_object_that_only_shares_the_name_can_opt_out(self):
        self.assertEqual(_lines("x = body.quantity or 0  # number-guard: not a record\n"), [])


class NumberGuardTreeTest(TestCase):
    async def test_the_tree_passes(self):
        self.assertEqual(check_dead_number_guards(_REPO, await gate_field_registry()), [])
