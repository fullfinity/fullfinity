# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Builder — the visual automation flow data-method contract over the free AutomationRule.

Runs under the test license bypass, so the enterprise gate is satisfied and we exercise the
happy path the FlowCanvas drives: flow_data shape, add/update/delete step, set_settings.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import get_model


async def _rule():
    model = await get_model("ModelRegistry").filter(name="Contact").first()
    return await get_model("AutomationRule").create(
        name="Flow rule", model=model.id, trigger="On Creation", active=True,
    )


class AutomationFlowContractTest(TestCase):
    async def test_flow_data_shape(self):
        rule = await _rule()
        await get_model("AutomationAction").create(automation=rule.id, kind="Update Record", name="Stamp")
        Rule = get_model("AutomationRule")
        data = await Rule.flow_data(automation_id=rule.id)
        assert data["automation"]["id"] == rule.id
        assert data["automation"]["target_model_name"] == "Contact"
        assert len(data["nodes"]) == 1 and data["nodes"][0]["kind"] == "Update Record"
        # Palette + option pickers the config panel needs.
        assert "Update Record" in data["palette"]["kinds"]
        assert "On Creation" in data["palette"]["triggers"]
        assert "models" in data["options"] and "webhooks" in data["options"]

    async def test_models_carry_a_label_and_a_class_name(self):
        """A person reads the model's LABEL ("Contact" for Contact, "Lead" for CrmLead); the
        field and filter builders need its class name. The canvas read `.model` off each option
        and always got nothing, so the subtitle printed the class name and a Create Record
        step's fields were picked from the wrong model."""
        rule = await _rule()
        data = await get_model("AutomationRule").flow_data(automation_id=rule.id)
        registry = await get_model("ModelRegistry").filter(name="CrmLead").first()
        if registry:
            option = next(m for m in data["options"]["models"] if m["id"] == registry.id)
            self.assertEqual(option["model"], "CrmLead")
            self.assertEqual(option["name"], registry.verbose_name)
        contact = next(m for m in data["options"]["models"] if m["model"] == "Contact")
        self.assertTrue(contact["name"])
        self.assertEqual(data["automation"]["target_model_label"], contact["name"])

    async def test_add_update_delete_step_and_branch(self):
        rule = await _rule()
        Rule = get_model("AutomationRule")
        Action = get_model("AutomationAction")

        root = await Rule.add_step(automation_id=rule.id, parent_id=None)
        assert root["id"]
        # A child branch under the root.
        child = await Rule.add_step(automation_id=rule.id, parent_id=root["id"])
        child_row = await Action.filter(id=child["id"]).first()
        assert child_row.parent_id == root["id"]

        await Rule.update_step(step_id=child["id"], vals={"kind": "Send Webhook", "name": "Notify"})
        assert (await Action.filter(id=child["id"]).first()).kind == "Send Webhook"

        # Deleting the root removes its subtree.
        await Rule.delete_step(step_id=root["id"])
        assert await Action.filter(id=root["id"]).first() is None
        assert await Action.filter(id=child["id"]).first() is None

    async def test_set_settings(self):
        rule = await _rule()
        Rule = get_model("AutomationRule")
        await Rule.set_settings(automation_id=rule.id, vals={"name": "Renamed", "run_as": "System"})
        fresh = await Rule.filter(id=rule.id).first()
        assert fresh.name == "Renamed" and fresh.run_as == "System"

    async def test_save_flow_reconciles_tree(self):
        # Explicit-save: create a root + child branch with client temp ids, then a second save
        # that edits the root and drops the child.
        rule = await _rule()
        Rule = get_model("AutomationRule")
        Action = get_model("AutomationAction")

        fresh = await Rule.save_flow(
            automation_id=rule.id,
            settings={"name": "Flow", "run_as": "System", "trigger": "On Creation"},
            nodes=[
                {"id": "tmp_1", "parent_id": None, "kind": "Update Record", "name": "Root", "field_values": {"website": "x"}},
                {"id": "tmp_2", "parent_id": "tmp_1", "kind": "Send Webhook", "name": "Notify"},
            ],
        )
        acts = await Action.filter(automation=rule.id).all()
        assert len(acts) == 2, acts
        root = next(a for a in acts if a.name == "Root")
        child = next(a for a in acts if a.name == "Notify")
        assert child.parent_id == root.id  # temp parent resolved to the real root id
        assert (await Rule.filter(id=rule.id).first()).run_as == "System"
        assert len(fresh["nodes"]) == 2

        # Second save: keep only the root (real id), renamed — the child is deleted.
        await Rule.save_flow(
            automation_id=rule.id, settings=None,
            nodes=[{"id": root.id, "parent_id": None, "kind": "Update Record", "name": "Root2"}],
        )
        acts2 = await Action.filter(automation=rule.id).all()
        assert len(acts2) == 1 and acts2[0].name == "Root2", acts2

    async def test_flow_list_and_create_automation(self):
        Rule = get_model("AutomationRule")
        created = await Rule.create_automation(name="Built here", model_name="Contact", trigger="On Update")
        assert created["id"]
        rows = await Rule.flow_list()
        row = next((r for r in rows if r["id"] == created["id"]), None)
        assert row and row["name"] == "Built here"
        assert row["model_name"] == "Contact" and row["trigger"] == "On Update"
