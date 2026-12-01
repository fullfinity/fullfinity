# SPDX-License-Identifier: Apache-2.0
"""Which form an action's records open in has ONE answer: the Form the action lists.

The create button and a record URL took the form from the action's `views`; clicking a row
on a List, Kanban, Calendar, Gantt or OrgChart took it from `action_ctx.form_identifier`,
and did nothing at all when that was absent. So seventeen actions that listed a Form but
named none — SaaS nodes and tenants, Deploy instances, licences, incidents, languages,
document folders — could create a record and never open one, with no error anywhere.
`get_action` now fills `form_identifier` from the Form it renders; one passed explicitly
still wins.

Also here: `model_own_view` (the ONE answer to "the model's own form" when nothing names
one), and the fixture for core ledger entry 42 (`key_dashboard_layouts_by_view`).

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_action_record_form
"""

from fullfinity.engine.action_builder import get_action, model_own_view
from fullfinity.engine.context import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.migrations import key_dashboard_layouts_by_view

_LIST_ARCH = [{"editable": False, "content": [{"type": "field", "name": "name"}]}]
_FORM_ARCH = [{"type": "field", "name": "name"}]


class ActionFixtures(TestCase):
    async def _view(self, identifier, view_type, arch, priority=1):
        return (await get_model("UiView").create(
            name=identifier, identifier=identifier, model="Company", type=view_type,
            arch=arch, module="core", priority=priority,
        ))[0]

    async def _action(self, identifier, views, modes, action_ctx=None):
        registry_row = await get_model("ModelRegistry").filter(model="Company").first()
        return (await get_model("WindowAction").create(
            name=identifier, identifier=identifier, module="core", model=registry_row.id,
            modes=modes, views=[["link", [v.id for v in views]]], action_ctx=action_ctx,
        ))[0]

    @staticmethod
    def _form_ref(payload):
        return (payload["ctx"] or {}).get("form_identifier")


class TestRecordsOpenInTheListedForm(ActionFixtures):
    async def test_a_listed_form_is_what_rows_open_in(self):
        """The bug itself: a List + Form action naming no form_identifier."""
        lst = await self._view("probe_company_list", "List", _LIST_ARCH)
        form = await self._view("probe_company_form", "Form", _FORM_ARCH)
        action = await self._action("probe_company_action", [lst, form], "List, Form")

        payload = await get_action(action_id=action.id)

        self.assertEqual(
            self._form_ref(payload), {"id": form.id, "name": "probe_company_form"},
            "a row must open in the Form the action lists — without this the click does nothing",
        )

    async def test_an_action_listing_no_form_and_naming_none_gets_none(self):
        lst = await self._view("probe_report_list", "List", _LIST_ARCH)
        action = await self._action("probe_report_action", [lst], "List")

        payload = await get_action(action_id=action.id)

        self.assertIsNone(self._form_ref(payload))

    async def test_a_named_form_on_an_action_listing_none_is_kept(self):
        """A report drilling into a record: listing no Form, it names one — the only answer."""
        lst = await self._view("probe_drill_list", "List", _LIST_ARCH)
        form = await self._view("probe_drill_form", "Form", _FORM_ARCH, priority=20)
        action = await self._action(
            "probe_drill_action", [lst], "List", action_ctx={"form_identifier": "probe_drill_form"}
        )

        payload = await get_action(action_id=action.id)

        self.assertEqual(self._form_ref(payload), {"id": form.id, "name": "probe_drill_form"})

    async def test_the_callers_context_is_not_written_back(self):
        lst = await self._view("probe_ctx_list", "List", _LIST_ARCH)
        form = await self._view("probe_ctx_form", "Form", _FORM_ARCH)
        action = await self._action("probe_ctx_action", [lst, form], "List, Form")
        callers = {"marker": 1}

        await get_action(action_id=action.id, ctx=callers)

        self.assertEqual(callers, {"marker": 1})


class TestModelOwnView(ActionFixtures):
    async def test_the_lowest_priority_form_is_the_models_own(self):
        """Every branch that finds "the model's form" by itself asks this one function."""
        own = await model_own_view("Company", "Form")
        quick = await self._view("probe_company_quick_form", "Form", _FORM_ARCH, priority=0)

        self.assertEqual((await model_own_view("Company", "Form")).id, quick.id)
        await quick.update(priority=99)
        self.assertEqual((await model_own_view("Company", "Form")).id, own.id)


class TestDashboardLayoutsMoveToTheirView(TestCase):
    """Fixture for ledger entry 42."""

    async def test_layouts_saved_under_the_fallback_key_become_homes(self):
        Preference = get_model("DashboardPreference")
        saved = (await Preference.create(dashboard_id="default_dashboard", name="Mine"))[0]
        other = (await Preference.create(dashboard_id="some_other_dashboard", name="Other"))[0]

        await key_dashboard_layouts_by_view(type(self).env)

        self.assertEqual(
            (await Preference.filter(id=saved.id).first()).dashboard_id, "home_dashboard_view"
        )
        self.assertEqual(
            (await Preference.filter(id=other.id).first()).dashboard_id, "some_other_dashboard"
        )
