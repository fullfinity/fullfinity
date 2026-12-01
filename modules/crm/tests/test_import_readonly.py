# SPDX-License-Identifier: Apache-2.0
"""System-managed CrmLead fields (next_activity_date, date_stage_changed,
date_action_last) are marked readonly and must never be writable through the
generic data importer, even if a user maps a column to one."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import elevate
from fullfinity.engine.api.api import transform_fields, import_file


class ReadonlyImportTest(TestCase):
    async def test_readonly_fields_stripped_by_transform(self):
        with elevate():
            _, data = await transform_fields(
                {
                    "name": "Lead X",
                    "date_stage_changed": "1999-01-01",
                    "next_activity_date": "1999-01-01",
                    "date_action_last": "1999-01-01",
                },
                "CrmLead",
                date_format="YYYY-MM-DD",
            )
            assert "date_stage_changed" not in data
            assert "next_activity_date" not in data
            assert "date_action_last" not in data
            assert data.get("name") == "Lead X"

    async def test_import_cannot_overwrite_readonly_field(self):
        with elevate():
            CrmLead = get_model("CrmLead")
            lead = await CrmLead.create(name="zzq Keep Stage")
            original = lead.date_stage_changed

            body = {
                "fields": ["name", "date_stage_changed"],
                "data": [
                    ["Name", "Stage Changed"],
                    ["zzq Keep Stage", "1999-01-01"],
                ],
                "match_fields": ["name"],
                "date_format": "YYYY-MM-DD",
            }
            await import_file("CrmLead", body)

            updated = await CrmLead.filter(id=lead.id).first()
            assert updated.date_stage_changed == original, "readonly field must not be overwritten by import"
