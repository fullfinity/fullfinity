# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.action_builder import resolve_inheritance, get_action


class SearchGroupInheritanceTest(TestCase):
    """The projects module contributes a `project` Organize-By group to the shared
    Timesheet search view via inheritance. The action-serving path must resolve that
    inheritance before serializing the search view — otherwise the child's operations
    never compose and the client only ever sees the base groups."""

    async def test_project_group_composes_into_timesheet_search_view(self):
        UiView = get_model("UiView")
        base = await UiView.filter(identifier="timesheet_search_view").first()
        self.assertIsNotNone(base, "base timesheet_search_view should exist")

        resolved = await resolve_inheritance(base)
        names = {n.get("name") for n in resolved.arch if isinstance(n, dict) and n.get("type") == "group"}
        self.assertIn("project", names, f"inheritance itself must compose project; got {names}")

    async def test_served_action_search_view_includes_project_group(self):
        # The real regression: get_action() serialized action.search_view WITHOUT
        # resolving inheritance, so the served Organize-By list dropped every inherited
        # group. Exercise the serving path any timesheet action goes through.
        WindowAction = get_model("WindowAction")
        action = await WindowAction.filter(search_view__identifier="timesheet_search_view").first()
        self.assertIsNotNone(action, "a timesheet action with the shared search view should exist")

        data = await get_action(identifier=action.identifier)
        search_view = data.get("search_view")
        self.assertIsNotNone(search_view, "action data should carry a search_view")
        names = {
            n.get("name")
            for n in (search_view.get("arch") or [])
            if isinstance(n, dict) and n.get("type") == "group"
        }
        self.assertIn("user", names)
        self.assertIn("date", names)
        self.assertIn("project", names, f"served search view dropped the inherited project group; got {names}")
