# SPDX-License-Identifier: Apache-2.0
"""A grouped pivot export must carry its hierarchy, not just leading spaces.

Every row used to be written the same way, nested only by two spaces per level in the
label — which spreadsheets collapse — so a group subtotal row was indistinguishable from
the detail rows under it and the sheet could not be read or summed. Measure headings were
rebuilt from the token ("Sum(Amount Total)") instead of the words the pivot shows.
"""

import io

import openpyxl

from fullfinity.engine.api.api import PivotExportPayload, export_pivot_to_xls
from fullfinity.engine.testing import TestCase


def _payload(**extra):
    leaf = lambda label, n: {"label": label, "values": {"_total_Count": n}}  # noqa: E731
    return PivotExportPayload(
        pivot_data={
            "rows": [
                {"label": "Acme", "values": {"_total_Count": 3},
                 "children": [leaf("Draft", 1), leaf("Posted", 2)]},
                {"label": "Globex", "values": {"_total_Count": 1},
                 "children": [leaf("Posted", 1)]},
            ],
            "columns": [],
            "totals": {"_total_Count": 4},
        },
        measures=["Count"],
        **extra,
    )


async def _workbook(payload):
    response = await export_pivot_to_xls("Contact", payload)
    return openpyxl.load_workbook(io.BytesIO(response.body))


class PivotExportTest(TestCase):
    async def test_group_rows_are_bold_outlined_and_indented(self):
        book = await _workbook(_payload(measure_labels={"Count": "Count"}))
        sheet = book.worksheets[0]
        # Row 1 headings, row 2 the grand total, then the tree.
        labels = [sheet.cell(r, 1).value for r in range(3, 8)]
        self.assertEqual(labels, ["Acme", "Draft", "Posted", "Globex", "Posted"])

        acme, draft = sheet.cell(3, 1), sheet.cell(4, 1)
        self.assertTrue(acme.font.b, "a group row is bold")
        self.assertFalse(draft.font.b, "a detail row is plain")
        self.assertIsNotNone(acme.fill.fgColor.rgb)
        # Real indentation, not leading spaces.
        self.assertEqual(draft.alignment.indent, 1)
        self.assertEqual(draft.value, "Draft")
        # Excel outline levels: detail rows sit one level below their group.
        self.assertEqual(sheet.row_dimensions[3].outlineLevel, 0)
        self.assertEqual(sheet.row_dimensions[4].outlineLevel, 1)

    async def test_headings_are_the_screen_labels(self):
        book = await _workbook(PivotExportPayload(
            pivot_data={"rows": [{"label": "Acme", "values": {"_total_Sum_of_amount_total": 5}}],
                        "columns": [], "totals": {"_total_Sum_of_amount_total": 5}},
            measures=["Sum_of_amount_total"],
            measure_labels={"Sum_of_amount_total": "Sum of Total Amount"},
        ))
        sheet = book.worksheets[0]
        heading_row = [c.value for c in sheet[1]]
        self.assertIn("Sum of Total Amount", heading_row)
        self.assertNotIn("Sum(Amount Total)", heading_row)

    async def test_flat_sheet_repeats_every_group_value(self):
        book = await _workbook(_payload(row_field_labels=["Customer", "Status"]))
        flat = book.worksheets[1]
        rows = [[c.value for c in row] for row in flat.iter_rows()]
        self.assertEqual(rows[0][:2], ["Customer", "Status"])
        self.assertEqual(
            [r[:3] for r in rows[1:]],
            [["Acme", "Draft", 1], ["Acme", "Posted", 2], ["Globex", "Posted", 1]],
        )
