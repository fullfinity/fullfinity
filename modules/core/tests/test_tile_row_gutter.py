# SPDX-License-Identifier: Apache-2.0
"""A row of tiles is spaced as tiles — decided once, the same way on both sides.

A form row's gutter is sized for columns of FIELDS (48px at md, 72px at lg). Overview
screens lay out KPI cards and chart panels in rows, and each had to write `gutter: 16` on
every such row to look right; CRM, Helpdesk, Payroll and the traffic overviews never did,
and drew their cards a hand-width apart with nothing reporting it. Now the renderer spaces a
row of tiles itself, and the views gate reports a `gutter:` written on one.

Two predicates answer "is this a row of tiles": `engine/view_defaults.is_tile_row` (the gate)
and `formUtils.isTileRow` (the renderer). Both read `tile_row_cases.json`; this file holds
the server to it, `app/src/utils/tileRow.agreement.test.js` the browser.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_tile_row_gutter
"""
import json
import os
import re
from pathlib import Path

from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_defaults import TILE_NODE_TYPES, TILE_ROW_GUTTER, TILE_WIDGETS, is_tile_row
from fullfinity.engine.view_terseness import iter_redundant

CASES = json.loads((Path(__file__).parent / "tile_row_cases.json").read_text(encoding="utf-8"))
_REPO = Path(__file__).resolve().parents[4]


class TestTileRowGutter(TestCase):
    async def test_every_shared_case(self):
        self.assertGreater(len(CASES["cases"]), 5)
        for case in CASES["cases"]:
            self.assertEqual(is_tile_row(case["row"]), case["tile"], case["name"])

    async def test_gate_reports_a_gutter_on_a_tile_row_only(self):
        for case in CASES["cases"]:
            row = json.loads(json.dumps(case["row"]))
            if str(row.get("type")).lower() != "row":
                continue
            row["type"] = "row"
            row.setdefault("properties", {})["gutter"] = 16
            keys = [key for _n, _p, key, _r in iter_redundant([row], "Form", {})]
            self.assertEqual("gutter" in keys, case["tile"], case["name"])

    async def test_browser_vocabulary_is_generated_from_this_one(self):
        path = _REPO / "app" / "src" / "utils" / "sharedVocabulary.generated.js"
        if not path.exists():
            self.skipTest("frontend source not present")
        match = re.search(r"export const TILE_ROW = (\{.*?\});", path.read_text(encoding="utf-8"), re.S)
        self.assertIsNotNone(match, "sharedVocabulary.generated.js carries no TILE_ROW — rebuild")
        self.assertEqual(
            json.loads(match.group(1)),
            {"gutter": TILE_ROW_GUTTER, "nodeTypes": sorted(TILE_NODE_TYPES), "widgets": sorted(TILE_WIDGETS)},
        )
