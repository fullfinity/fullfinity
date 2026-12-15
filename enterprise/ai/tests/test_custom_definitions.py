# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The assistant sees what a customer built: custom models and custom fields.

A workspace's own models (a `CustomModel`) and the fields it adds to ours (a `CustomField`
on Contact) are composed into the same registry the assistant's tools read, so nothing here
is special-cased. These pin that it stays so: were the tools ever to read a list of their
own, a customer's custom data would quietly drop out of every answer — no error, just an
assistant saying the thing does not exist.

Run with:
    ./fullfinity-server -c config.yaml test --module ai -k custom_definitions
"""
from fullfinity.engine.assistant.tools import (
    get_model_schema,
    get_record,
    list_models,
    query_records,
)
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# Each test makes its own model: the table is created by DDL outside the test's transaction,
# so a second test reusing one name would find it and have to drop it mid-run.
_names = iter(f"AiProbeEquipment{chr(code)}" for code in range(ord("A"), ord("Z") + 1))


class TestCustomDefinitionsReachTheAssistant(TestCase):
    async def setUp(self):
        self.model = next(_names)
        self.custom = custom = (await get_model("CustomModel").create(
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

    async def test_a_custom_model_is_listed_with_its_label(self):
        listed = {entry["model"]: entry["label"] for entry in await list_models()}
        self.assertEqual(listed.get(self.model), "Equipment")

    async def test_a_custom_models_fields_are_described(self):
        fields = (await get_model_schema(self.model))["fields"]
        self.assertEqual(fields["condition"]["label"], "Condition")
        self.assertEqual(fields["condition"]["choices"], ["Working", "Broken"])

    async def test_a_custom_model_is_queried_and_read(self):
        record = (await get_model(self.model).create(name="Drill", condition="Broken"))[0]
        found = await query_records(self.model, filter="Q(condition='Broken')",
                                    fields=["name", "condition"])
        self.assertEqual([row["name"] for row in found["records"]], ["Drill"])
        self.assertEqual((await get_record(self.model, record.id))["condition"], "Broken")

    async def test_a_custom_field_on_a_built_in_model_is_described_and_read(self):
        field = (await get_model_schema("Contact"))["fields"][self.contact_field]
        self.assertEqual(field["label"], "Loyalty Tier")

        await get_model("Contact").create(name="Tiered Customer", **{self.contact_field: "Gold"})
        found = await query_records(
            "Contact", filter=f"Q({self.contact_field}='Gold')",
            fields=["name", self.contact_field],
        )
        self.assertEqual([row["name"] for row in found["records"]], ["Tiered Customer"])
        self.assertEqual(found["records"][0][self.contact_field], "Gold")

    async def test_an_employee_reads_a_custom_model_through_the_assistant(self):
        """The assistant runs as the person asking. A new custom model is readable by every
        internal user once its screens are generated (that is when access is granted), so the
        assistant must be able to read it for one, not only for the administrator the
        fixtures run as."""
        await self.custom.action_generate_views()
        await get_model(self.model).create(name="Ladder")
        async with self.act_as_role("core_internal"):
            self.assertIn(self.model, {entry["model"] for entry in await list_models()})
            found = await query_records(self.model, fields=["name"])
        self.assertIn("Ladder", [row["name"] for row in found["records"]])
