# SPDX-License-Identifier: Apache-2.0
"""
Tests for the sandboxed formula evaluator (engine/safe_eval.py).

safe_eval evaluates user/data-defined formulas (tax-return boxes, financial-report
lines) without Python's eval(). These tests pin down both the arithmetic it must
support and — critically — that it rejects every code-execution / introspection
attempt, since formulas are authored as data.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.safe_eval import safe_eval, FormulaError


NS = {"B1": 100.0, "B2": 20.0, "B3": 120.0, "B4": 50.0, "revenue": 1000.0, "cogs": 600.0}


class TestSafeEvalArithmetic(TestCase):
    async def test_addition_and_subtraction(self):
        self.assertEqual(safe_eval("B1+B2", NS), 120.0)
        self.assertEqual(safe_eval("B3-B4", NS), 70.0)

    async def test_mult_div_precedence(self):
        self.assertEqual(safe_eval("B1*2 - B2/2", NS), 190.0)
        self.assertEqual(safe_eval("(B1+B2)*2", NS), 240.0)

    async def test_unary_minus(self):
        self.assertEqual(safe_eval("-B2", NS), -20.0)

    async def test_helper_functions(self):
        self.assertEqual(safe_eval("abs(B4-B3)", NS), 70.0)
        self.assertEqual(safe_eval("max(B1, B2)", NS), 100.0)
        self.assertEqual(safe_eval("min(B1, B2)", NS), 20.0)
        self.assertEqual(safe_eval("round(B1/3, 2)", NS), 33.33)

    async def test_formula_over_named_lines(self):
        self.assertEqual(safe_eval("revenue - cogs", NS), 400.0)

    async def test_division_by_zero_is_zero(self):
        # A blank/zero denominator reads as zero, not a crash.
        self.assertEqual(safe_eval("B1/0", NS), 0.0)


class TestSafeEvalRejects(TestCase):
    """Every one of these must raise FormulaError — never execute."""

    def _assert_rejected(self, expr):
        with self.assertRaises(FormulaError):
            safe_eval(expr, NS)

    async def test_rejects_code_execution(self):
        self._assert_rejected("__import__('os').system('echo pwned')")
        self._assert_rejected('open("/etc/passwd")')
        self._assert_rejected('exec("x=1")')
        self._assert_rejected("lambda: 1")

    async def test_rejects_introspection(self):
        self._assert_rejected("().__class__.__bases__")
        self._assert_rejected("B1.__class__")

    async def test_rejects_unknown_names(self):
        self._assert_rejected("unknown_name")
        self._assert_rejected("B1 + missing")

    async def test_rejects_disallowed_operators(self):
        self._assert_rejected("B1 and B2")
        self._assert_rejected("B1 == B2")
        self._assert_rejected("B1 if B1 else B2")
        self._assert_rejected("B1 ** 2")  # pow not in the allow-list

    async def test_rejects_comprehensions_and_bool_literals(self):
        self._assert_rejected("[x for x in range(10)]")
        self._assert_rejected("True")
        self._assert_rejected("False")

    async def test_rejects_empty(self):
        self._assert_rejected("")
        self._assert_rejected("   ")
