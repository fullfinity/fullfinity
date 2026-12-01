# SPDX-License-Identifier: Apache-2.0
"""A search view's filters, groupings and browse panels are gated like every other view.

The search view is served without going through `process_views`, and it used to skip the
per-request gating as well. So a `visible_setting:` on a filter or a group-by was accepted
at save and then ignored: about ten inventory search views gate their Warehouse grouping on
the multi-warehouse setting, and every one of them showed on single-warehouse installs.
`groups:` on a search node was ignored the same way — the search panel never applied it.
Nothing raised either time; the facet was simply there.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k search_view_gating
"""

import copy

from fullfinity.engine.action_builder import apply_search_view_gating, get_action
from fullfinity.engine.context import env_ctx, get_model
from fullfinity.engine.testing import TestCase

_LIST_ARCH = [{"editable": False, "content": [{"type": "field", "name": "name"}]}]

_SEARCH_ARCH = [
    {"type": "filter", "identifier": "probe_always", "description": "Always",
     "filter": "(Q(name__isnull=False))"},
    {"type": "filter", "identifier": "probe_gated_filter", "description": "Gated Filter",
     "filter": "(Q(name__isnull=False))",
     "properties": {"visible_setting": "Q(use_portal=True)"}},
    {"type": "group", "identifier": "probe_gated_group", "name": "currency",
     "description": "Gated Group", "properties": {"visible_setting": "Q(use_portal=True)"}},
    {"type": "filter", "identifier": "probe_admin_only", "description": "Admin Only",
     "filter": "(Q(name__isnull=False))", "properties": {"groups": ["core_admin"]}},
    {"type": "filter", "identifier": "probe_internal", "description": "Internal",
     "filter": "(Q(name__isnull=False))", "properties": {"groups": ["core_internal"]}},
]


def _identifiers(payload):
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("identifier"):
                found.append(node["identifier"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk((payload.get("search_view") or {}).get("arch"))
    return found


class TestSearchViewGating(TestCase):
    async def _action(self):
        UiView = get_model("UiView")
        lst = (await UiView.create(
            name="probe_sg_list", identifier="probe_sg_list", model="Company", type="List",
            arch=_LIST_ARCH, module="core",
        ))[0]
        search = (await UiView.create(
            name="probe_sg_search", identifier="probe_sg_search", model="Company", type="Search",
            arch=copy.deepcopy(_SEARCH_ARCH), module="core",
        ))[0]
        registry_row = await get_model("ModelRegistry").filter(model="Company").first()
        return (await get_model("WindowAction").create(
            name="probe_sg_action", identifier="probe_sg_action", module="core",
            model=registry_row.id, modes="List", views=[["link", [lst.id]]],
            search_view=search.id,
        ))[0]

    async def _set_portal(self, value):
        env = env_ctx.get()
        await get_model("CompanyConfig").set_value("use_portal", value, env.company_id)

    async def test_a_filter_gated_off_by_its_setting_is_absent(self):
        action = await self._action()
        await self._set_portal(False)
        ids = _identifiers(await get_action(action_id=action.id))
        self.assertIn("probe_always", ids)
        self.assertNotIn("probe_gated_filter", ids)
        self.assertNotIn("probe_gated_group", ids)

    async def test_a_filter_gated_on_by_its_setting_is_present(self):
        action = await self._action()
        await self._set_portal(True)
        ids = _identifiers(await get_action(action_id=action.id))
        self.assertIn("probe_gated_filter", ids)
        self.assertIn("probe_gated_group", ids)

    async def test_a_node_whose_groups_the_user_lacks_is_absent(self):
        action = await self._action()
        async with self.act_as_role("core_internal"):
            ids = _identifiers(await get_action(action_id=action.id))
        self.assertIn("probe_internal", ids)
        self.assertNotIn("probe_admin_only", ids)

    async def test_gating_reaches_nodes_nested_in_a_group(self):
        await self._set_portal(False)
        view = {"arch": [{"type": "group", "identifier": "outer", "content": [
            {"type": "group", "identifier": "inner_gated", "name": "currency",
             "properties": {"visible_setting": "Q(use_portal=True)"}},
            {"type": "group", "identifier": "inner_kept", "name": "currency"},
        ]}]}
        await apply_search_view_gating(view, "Company")
        self.assertEqual(_identifiers({"search_view": view}), ["outer", "inner_kept"])
