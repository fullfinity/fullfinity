# SPDX-License-Identifier: Apache-2.0
"""Employee tags have a setup screen: typed onto an employee, renamed/recoloured/deleted here.

Run with:
    ./fullfinity-server -c config.yaml test --module hr -k employee_tag_setup
"""

from fullfinity.engine.base import *
from fullfinity.engine.testing import TestCase


def _links(tree):
    if isinstance(tree, dict):
        if tree.get("type") == "settingsLink":
            yield tree.get("properties", {}).get("action")
        for value in tree.values():
            yield from _links(value)
    elif isinstance(tree, list):
        for item in tree:
            yield from _links(item)


class TestEmployeeTagSetup(TestCase):
    async def test_setup_link_and_editable_list(self):
        UiView = get_model("UiView")
        WindowAction = get_model("WindowAction")
        tab = await UiView.filter(identifier="configuration_form_view_hr").get()
        self.assertIn("hr_employee_tag_action", set(_links(tab.arch)))
        action = await WindowAction.filter(identifier="hr_employee_tag_action").get()
        await action.fetch_related("views")
        self.assertEqual([v.identifier for v in action.views], ["hr_employee_tag_list_view"])
        self.assertTrue(action.views[0].arch[0].get("editable"))

    async def test_hr_assistant_maintains_hr_user_reads(self):
        EmployeeTag = get_model("EmployeeTag")
        async with self.act_as_role("core_internal", "hr_assistant"):
            tag = await EmployeeTag.create(name="Probe Night Shift", color="#C5E3ED")
            await tag.update(name="Probe Late Shift")
        async with self.act_as_role("core_internal", "hr_user"):
            self.assertIsNotNone(await EmployeeTag.filter(id=tag.id).first())
            with self.assertRaises(AccessError):
                await EmployeeTag.create(name="Not Allowed")

    async def test_deleting_a_tag_in_use_detaches_it(self):
        Employee = get_model("Employee")
        EmployeeTag = get_model("EmployeeTag")
        tag = await EmployeeTag.create(name="Probe Remote")
        employee = await Employee.create(name="Probe Employee", tags=[["link", [tag.id]]])
        await tag.delete()
        fresh = await Employee.filter(id=employee.id).get()
        await fresh.fetch_related("tags")
        self.assertEqual(list(fresh.tags), [])
