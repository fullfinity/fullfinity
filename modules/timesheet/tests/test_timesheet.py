# SPDX-License-Identifier: Apache-2.0
"""Base Timesheet model — the shared time-logging ledger.

Covers the common fields, defaults, and hours validation. The task/ticket columns apps
add are exercised in the projects/helpdesk suites.
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, ValidationError


class TestTimesheet(TestCase):
    async def test_create_defaults(self):
        Timesheet = get_model("Timesheet")
        ts = (await Timesheet.create(hours=2.0, description="Reviewed the spec"))[0]
        self.assertEqual(ts.hours, 2.0)
        self.assertEqual(ts.date, date.today())
        self.assertEqual(ts.description, "Reviewed the spec")

    async def test_description_updates(self):
        Timesheet = get_model("Timesheet")
        ts = (await Timesheet.create(hours=1.0, description="draft"))[0]
        await ts.update(description="final wording")
        reloaded = await Timesheet.filter(id=ts.id).bypass_cache().first()
        self.assertEqual(reloaded.description, "final wording")

    async def test_negative_hours_rejected(self):
        Timesheet = get_model("Timesheet")
        with self.assertRaises((ValidationError, Exception)):
            await Timesheet.create(hours=-1.0)


def _fields(arch):
    """Every `field` node of an arch, at any depth."""
    out = []
    stack = [arch]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            if node.get("type") == "field":
                out.append(node)
            stack.extend(v for v in node.values() if isinstance(v, (list, dict)))
    return out


class TestTimesheetEntryViews(TestCase):
    """The description of a time entry is typed where the entry is made — the timesheet's
    own form and the editable grid on a task's Timesheets tab. Both used the `Text` widget,
    which only DISPLAYS a value, so neither offered an input for it: a "Description"
    caption with nothing under it on the form, an un-typeable cell in the grid."""

    async def test_description_is_an_input_where_time_is_entered(self):
        UiView = get_model("UiView")
        for identifier in ("timesheet_form_view", "timesheet_inline_list_view"):
            view = await UiView.filter(identifier=identifier).get()
            nodes = [n for n in _fields(view.arch) if n.get("name") == "description"]
            self.assertTrue(nodes, f"{identifier} has no description field")
            for node in nodes:
                widget = (node.get("properties") or {}).get("widget")
                self.assertNotEqual(widget, "Text", f"{identifier}: description is display-only")
