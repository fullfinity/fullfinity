# SPDX-License-Identifier: Apache-2.0
"""The till's line tax math and the server's are one answer, not two.

The register totals a ticket offline (``app/src/components/PosRegister/taxMath.js``);
``Tax.compute_tax`` / ``Tax.compute_line`` are what the shift close books, and what every
other document line gives for the same inputs. Both are asserted against
``taxMath.fixture.json`` — the JS side in ``taxMath.test.js``, this side here — so a change
to either that the other does not follow fails a build instead of a cash-up.
"""

import json
from pathlib import Path
from types import SimpleNamespace

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# Beside the JS it pins, like receiptBlocks.fixture.json: two copies would be two contracts.
_FIXTURE = (
    Path(__file__).resolve().parents[4]
    / "app" / "src" / "components" / "PosRegister" / "taxMath.fixture.json"
)
_DATA = json.loads(_FIXTURE.read_text(encoding="utf-8"))
CASES = _DATA["cases"]
DISCOUNT_CASES = _DATA["discount_cases"]
LINE_CASES = _DATA["line_cases"]
SPREAD_CASES = _DATA["spread_cases"]


def _tax(spec):
    # The fields compute_tax reads, under the names the register payload maps them from.
    return SimpleNamespace(
        name=spec["label"],
        rate=spec["rate"],
        computation_method="Inclusive" if spec["inclusive"] else "Exclusive",
        affect_subsequent_taxes=spec["compounds"],
        sequence=spec["sequence"],
        # A reverse-charge tax adds nothing to the bill; the till never sells one.
        self_assessed=False,
    )


class TaxMathParityTest(TestCase):
    async def test_server_matches_every_shared_case(self):
        Tax = get_model("Tax")
        for case in CASES:
            result = await Tax.compute_tax(
                [_tax(spec) for spec in case["taxes"]], case["amount"], totals_only=True
            )
            for key, expected in (
                ("total_excluded", case["net"]),
                ("total", case["tax"]),
                ("total_included", case["total"]),
            ):
                self.assertAlmostEqual(result[key], expected, places=9, msg=f"{case['name']}: {key}")

    async def test_the_discounted_base_matches_the_till(self):
        """A line is taxed on what is left after its share of a promotion — on both sides."""
        from fullfinity.modules.pos.models.pos_sale import taxable_fraction

        for case in DISCOUNT_CASES:
            self.assertAlmostEqual(
                taxable_fraction(case["net"], case["share"]), case["fraction"], places=9,
                msg=case["name"],
            )


    async def test_a_rounded_line_matches_the_till(self):
        """Every document line rounds through Tax.compute_line; the till's lineAmounts too."""
        Tax = get_model("Tax")
        for case in LINE_CASES:
            amounts = await Tax.compute_line(
                [_tax(spec) for spec in case["taxes"]], 1, case["amount"],
                currency=SimpleNamespace(rounding=10 ** -case["dp"]), fraction=case["fraction"],
            )
            for key in ("subtotal", "tax", "total"):
                self.assertEqual(amounts[key], case[key], msg=f"{case['name']}: {key}")

    async def test_a_split_matches_the_till(self):
        from fullfinity.engine.utils import spread_rounded

        for case in SPREAD_CASES:
            self.assertEqual(
                spread_rounded(case["weights"], case["total"], 10 ** -case["dp"]), case["parts"],
                msg=case["name"],
            )
