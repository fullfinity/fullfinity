# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A connected assistant works on what a customer built: custom models and custom fields.

They are composed into the registry the MCP tools read, so a custom model is described,
created, changed and aggregated exactly like one we ship, and a field a customer added to
Contact is written like any other. These pin that — if MCP ever kept a list of its own, a
customer's own data would silently be "a model that does not exist".

Run with:
    ./fullfinity-server -c config.yaml test --module mcp -k custom_definitions
"""
from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.mcp.services import reads, writes

# Each test makes its own model: the table is created by DDL outside the test's transaction,
# so a second test reusing one name would find it and have to drop it mid-run.
_names = iter(f"McpProbeEquipment{chr(code)}" for code in range(ord("A"), ord("Z") + 1))


class TestCustomDefinitionsThroughMcp(TestCase):
    async def setUp(self):
        self.model = next(_names)
        custom = (await get_model("CustomModel").create(
            name=self.model, display_name="Equipment",
        ))[0]
        await get_model("CustomField").create(
            name="condition", custom_model=custom.id, label="Condition",
            field_type="Selection", selection_options=["Working", "Broken"],
        )
        contact_reg = await get_model("ModelRegistry").filter(model="Contact").first()
        self.contact_field = (await get_model("CustomField").create(
            label="Loyalty Tier", field_type="Char", target_model=contact_reg.id,
        ))[0].name

    async def test_a_custom_model_is_described(self):
        fields = (await reads.describe_model(self.model))["fields"]
        self.assertEqual(fields["condition"]["choices"], ["Working", "Broken"])

    async def test_a_custom_model_is_created_updated_and_aggregated(self):
        await writes.create_record(self.model, {"name": "Drill", "condition": "Working"})
        record = await get_model(self.model).filter(name="Drill").first()
        self.assertEqual(record.condition, "Working")
        await writes.update_record(self.model, record.id, {"condition": "Broken"})
        record = await get_model(self.model).filter(name="Drill").first()
        self.assertEqual(record.condition, "Broken")

        totals = await reads.aggregate_records(self.model, group_by=["condition"])
        self.assertIn("Broken", str(totals))

    async def test_a_custom_choice_is_checked_like_a_shipped_one(self):
        """The miscased-choice refusal covers a customer's own Selection too."""
        with self.assertRaises(UserError) as caught:
            await writes.create_record(self.model, {"name": "Saw", "condition": "broken"})
        self.assertIn("Broken", str(caught.exception))

    async def test_a_custom_field_on_contact_is_written(self):
        await writes.create_record(
            "Contact", {"name": "Tiered Customer", self.contact_field: "Gold"},
        )
        found = await get_model("Contact").filter(**{self.contact_field: "Gold"}).all()
        self.assertEqual([c.name for c in found], ["Tiered Customer"])
