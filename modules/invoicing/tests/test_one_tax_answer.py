# SPDX-License-Identifier: Apache-2.0
"""A line's total is `Tax.compute_tax`'s answer, never the price plus its tax.

`compute_tax` is handed what a line costs AS ENTERED — tax-inclusive when an inclusive
tax applies — and answers the net, the tax and the total. Seven document lines once took
only the tax from it and added it back onto that same price, so a 110 line "incl. 10%"
totalled 121 on an order and posted 120 to the customer's account: an inclusive price
taxed twice. Every one of them read as obviously right, which is why a scan pins it
rather than a comment: adding anything to the base you handed `compute_tax` is the
mistake. Read `total_excluded` / `total_included` instead.

Passing `from_net=True` says the base IS the net (a stored line subtotal); adding its tax
then is correct, and is not flagged.
"""

import ast
import textwrap
from pathlib import Path

import fullfinity
from fullfinity.engine.testing import TestCase

_ROOTS = ("modules", "enterprise")


def _scanned_files():
    """Every first-party module file: the product roots, and the repo's own `custom/`
    tree (the platform's modules) — a pin that skips them misses code that ships."""
    package = Path(fullfinity.__file__).resolve().parent
    roots = [package / root for root in _ROOTS] + [package.parent / "custom"]
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.py")):
            if "tests" not in path.parts:
                yield path, path.relative_to(package.parent).as_posix()


def _compute_tax_call(node):
    if isinstance(node, ast.Await):
        node = node.value
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "compute_tax"
    ):
        return node
    return None


def _gross_base(call):
    """The base a call hands over as entered (not declared net), or None."""
    for kw in call.keywords:
        if kw.arg == "from_net" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            return None
    for kw in call.keywords:
        if kw.arg == "base_amount":
            return kw.value
    return call.args[1] if len(call.args) > 1 else None


def base_plus_tax(source: str, label: str = "<source>") -> list[str]:
    """Every `<base> + …` in a function that handed `<base>` to compute_tax as entered."""
    findings = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        bases = set()
        for node in ast.walk(fn):
            call = _compute_tax_call(node)
            base = _gross_base(call) if call is not None else None
            if base is not None and not isinstance(base, ast.Constant):
                bases.add(ast.dump(base))
        if not bases:
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                if ast.dump(node.left) in bases or ast.dump(node.right) in bases:
                    findings.append(f"{label}:{node.lineno}: {ast.unparse(node)}")
    return findings


class TestOneTaxAnswer(TestCase):
    async def test_no_line_adds_tax_to_the_price_it_was_given(self):
        findings = []
        for path, relative in _scanned_files():
            findings += base_plus_tax(path.read_text(encoding="utf-8"), relative)
        self.assertEqual(
            findings,
            [],
            "Tax added onto the price handed to Tax.compute_tax — an inclusive price is "
            "taxed twice. Use the result's total_excluded / total_included:\n  "
            + "\n  ".join(findings),
        )

    async def test_the_scan_sees_the_mistake(self):
        """A scan that matches nothing looks exactly like a clean tree."""
        shipped = textwrap.dedent(
            """
            async def compute_amounts(self):
                for record in self:
                    tax_result = await Tax.compute_tax(list(record.taxes), record.subtotal, totals_only=True)
                    tax_amount = tax_result.get("total", 0.0)
                    record.price_total = record.subtotal + tax_amount
            """
        )
        local = textwrap.dedent(
            """
            async def compute_line_total(self):
                subtotal = self.quantity * self.unit_price
                tax_result = await get_model("Tax").compute_tax(taxes, subtotal, False, totals_only=True)
                self.total = subtotal + tax_result["total"]
            """
        )
        self.assertEqual(len(base_plus_tax(shipped)), 1)
        self.assertEqual(len(base_plus_tax(local)), 1)

    async def test_the_right_shapes_pass(self):
        correct = textwrap.dedent(
            """
            async def compute_amounts(self):
                result = await Tax.compute_tax(taxes, priced, totals_only=True)
                self.subtotal = result["total_excluded"]
                self.price_total = result["total_included"]

            async def compute_totals(self):
                result = await Tax.compute_tax(taxes, self.untaxed, from_net=True)
                self.total = self.untaxed + result["total"]
            """
        )
        self.assertEqual(base_plus_tax(correct), [])


# Where a tax rule may be applied: TaxRule itself — `line_taxes` for a line derived from
# its product, `applied_taxes` for taxes somebody chose. Anywhere else is a copy of the
# derivation, and copies are how six line models came to disagree: one mapped at product
# pick, invoices mapped again at every total.
_MAP_TAX_CALLERS = {
    "fullfinity/modules/invoicing/models/tax_rule.py",
    # TaxRule's own extension: the One-Stop Shop overrides `map_tax` for a rule that charges
    # the destination country's VAT, and calls the base mapping for every other rule.
    "fullfinity/modules/l10n_eu_oss/models/tax_rule_oss.py",
}


class TestOneTaxRuleDerivation(TestCase):
    async def test_a_rule_is_applied_in_one_place(self):
        found = []
        for path, relative in _scanned_files():
            if ".map_tax(" in path.read_text(encoding="utf-8") and relative not in _MAP_TAX_CALLERS:
                found.append(relative)
        self.assertEqual(
            found,
            [],
            "A tax rule applied outside TaxRule — derive a line's taxes with "
            "`TaxRule.line_taxes(variant, side, rule)`, or apply a rule to chosen taxes "
            "with `TaxRule.applied_taxes(taxes, rule)`:\n  "
            + "\n  ".join(found),
        )



# Where a line's figures may be derived from its taxes: Tax itself. Everything else asks
# `Tax.compute_line` (a line's subtotal, tax and total), `Tax.split_tax` (that tax over its
# taxes and accounts), `Tax.compute_breakdown` or `Tax.price_for_net`. Seven line models
# once assembled their figures around `compute_tax` themselves, and disagreed on whether
# to round: an invoice could differ by a cent from the order it was raised from.
_COMPUTE_TAX_CALLERS = {
    "fullfinity/modules/invoicing/models/tax.py",
}


class TestOneLineAnswer(TestCase):
    async def test_line_figures_come_from_one_place(self):
        found = []
        for path, relative in _scanned_files():
            if ".compute_tax(" in path.read_text(encoding="utf-8") and relative not in _COMPUTE_TAX_CALLERS:
                found.append(relative)
        self.assertEqual(
            found,
            [],
            "A line's figures derived outside Tax — call `Tax.compute_line` for a line's "
            "subtotal/tax/total, `Tax.split_tax` to post or print its tax by account:\n  "
            + "\n  ".join(found),
        )
