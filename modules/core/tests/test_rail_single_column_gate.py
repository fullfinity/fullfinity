# SPDX-License-Identifier: Apache-2.0
"""`check --only views` refuses side-by-side columns inside a form's Properties rail.

The rail is a narrow strip: a half-width pair in it truncated a manufacturing order's unit
picker to "U…", and the pattern had spread to seven forms with nothing raising.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import check_rail_single_column


def _pair():
    return {
        "type": "row",
        "content": [
            {"type": "column", "span": 6, "content": [{"type": "field", "name": "quantity"}]},
            {"type": "column", "span": 6, "content": [{"type": "field", "name": "uom"}]},
        ],
    }


class TestRailSingleColumnGate(TestCase):
    async def test_a_pair_in_the_rail_is_refused(self):
        arch = [{"type": "propertiesPanel", "content": [{"type": "column", "content": [_pair()]}]}]
        findings = check_rail_single_column(arch)
        self.assertEqual(len(findings), 1)
        self.assertIn("quantity, uom", findings[0])

    async def test_a_pair_on_the_canvas_is_fine(self):
        arch = [{"type": "propertiesPanel", "content": [{"type": "field", "name": "name"}]}, _pair()]
        self.assertEqual(check_rail_single_column(arch), [])

    async def test_a_full_width_row_in_the_rail_is_fine(self):
        row = {"type": "row", "content": [{"type": "column", "span": 12, "content": []}]}
        self.assertEqual(check_rail_single_column([{"type": "propertiesPanel", "content": [row]}]), [])
