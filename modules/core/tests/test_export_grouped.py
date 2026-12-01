# SPDX-License-Identifier: Apache-2.0
"""A grouped export puts each row in its group and each value under its own header.

Exporting a grouped list used to (a) group every row under "None" when the grouping field
was not one of the exported columns — the rows were fetched without it — and (b) write the
values one column left of their headers, because the group-title column was added to the
header row only.
"""

import io

import openpyxl

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import elevate
from fullfinity.engine.api.api import ExportPayload, export_class_data


class GroupedExportTest(TestCase):
    async def _sheet(self, payload):
        response = await export_class_data("Contact", payload)
        return openpyxl.load_workbook(io.BytesIO(response.body)).active

    async def test_grouped_by_a_field_not_exported(self):
        with elevate():
            Contact = get_model("Contact")
            await Contact.create(name="Zx Export Person", entity_type="Person")
            await Contact.create(name="Zx Export Firm", entity_type="Company")
            sheet = await self._sheet(
                ExportPayload(
                    filter_str="Q(name__startswith='Zx Export')",
                    fields=["name"],
                    group_fields=[{"field": "entity_type"}],
                )
            )
        rows = [[cell.value for cell in row] for row in sheet.iter_rows()]
        assert rows[0][1] == "Name", rows[0]
        titles = {row[0] for row in rows[1:] if row[0]}
        assert titles == {"Person (1)", "Company (1)"}, rows
        # Each value sits under its header, beside its own group.
        group = None
        placed = {}
        for row in rows[1:]:
            if row[0]:
                group = row[0]
            else:
                placed[row[1]] = group
        assert placed == {"Zx Export Person": "Person (1)", "Zx Export Firm": "Company (1)"}, rows

    async def test_ungrouped_columns_unchanged(self):
        with elevate():
            await get_model("Contact").create(name="Zx Export Solo", entity_type="Person")
            sheet = await self._sheet(
                ExportPayload(filter_str="Q(name='Zx Export Solo')", fields=["name", "entity_type"])
            )
        rows = [[cell.value for cell in row] for row in sheet.iter_rows()]
        assert rows == [["Name", rows[0][1]], ["Zx Export Solo", "Person"]], rows
