# SPDX-License-Identifier: Apache-2.0
"""
Action dispatch surface — /api/execute only invokes PUBLIC methods.

A leading-underscore method name is an internal helper, never a client-callable action.
`execute_method` refuses to dispatch it (403) purely by NAME, before resolving the class or
touching the attribute. This keeps the callable surface finite:

  - the approval gate keys on the method name (`_check_action_blocked_by_approval`), so a
    private mutator reachable by name could dodge a rule's `blocking_actions` list;
  - an internal helper could be run out of the sequence its public caller enforces.

Both are shut off at the door regardless of ACL/elevate — this is a surface guard, not an
access check.
"""

from fastapi import HTTPException

from fullfinity.engine.action_builder import _method_needs_records, process_views
from fullfinity.engine.base import UserError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.api.api import execute_method


class TestActionSurface(TestCase):
    async def setUp(self):
        await super().setUp()
        admin = await self.ensure_admin_user()
        self.act_as(admin)

    async def test_action_surface_rejects_private_method(self):
        # A leading underscore => internal helper => never dispatchable, even for a real model
        # and even as admin. Rejected by name before get_model/getattr, so the method need not
        # exist — the name alone is disqualifying.
        with self.assertRaises(HTTPException) as ctx:
            await execute_method("Params", "_apply_secret_mutation", request=None)
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_action_surface_rejects_dunder_method(self):
        # Dunders are underscore-prefixed too — e.g. no reaching __init__/__class__ over RPC.
        with self.assertRaises(HTTPException) as ctx:
            await execute_method("Params", "__init__", request=None)
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_action_surface_instance_method_without_records_asks_for_a_selection(self):
        """An instance action dispatched with no ids is "nothing was selected", not a bug.

        A list's selection action reaches this with an empty id list whenever it is clicked
        before any row is ticked. Called unbound the method raises a bare `missing 1 required
        positional argument: 'self'`, which the client renders as a 500 traceback modal over
        what is really a missing first step — so the endpoint names the step instead.
        """
        with self.assertRaises(UserError) as ctx:
            await execute_method("Activity", "action_done", request=None)
        self.assertIn("Select at least one record", str(ctx.exception))

    def test_instance_method_detection_matches_the_dispatcher(self):
        # Same question the dispatcher asks before refusing an empty selection: does this
        # method take `self`? A `cls`-first method is promoted to a classmethod and runs fine
        # with nothing selected.
        self.assertTrue(_method_needs_records("Language", "action_load_translations"))
        self.assertFalse(_method_needs_records("Module", "refresh_license"))
        # Unknowable => leave the button alone rather than guess.
        self.assertIsNone(_method_needs_records("NoSuchModel", "whatever"))
        self.assertFalse(_method_needs_records("Language", "no_such_method"))

    async def test_list_button_needing_a_selection_is_marked_for_the_toolbar(self):
        """The toolbar withholds a selection-bound button until rows are ticked, and it decides
        by `properties.instance`. That flag is derived from the method signature during view
        hydration, so a view cannot ship a button that is permanently present and permanently
        unclickable (Languages → Reload Translations did exactly that)."""
        arch = [
            {
                "type": "actionButton",
                "anchor": "reload",
                "properties": {"method": "action_load_translations", "label": "Reload"},
            },
            {
                "type": "actionButton",
                "anchor": "always",
                "properties": {"method": "name_search", "label": "Search"},
            },
        ]
        hydrated, _ = await process_views(arch, view_model="Language", view_type="List")
        self.assertTrue(hydrated[0]["properties"]["instance"])
        # A classmethod runs with no selection — nothing to withhold.
        self.assertNotIn("instance", hydrated[1]["properties"])

    async def test_form_buttons_are_never_marked(self):
        # A Form always has its record, so the flag would only confuse the header's own split.
        arch = [
            {
                "type": "actionButton",
                "anchor": "reload",
                "properties": {"method": "action_load_translations", "label": "Reload"},
            }
        ]
        hydrated, _ = await process_views(arch, view_model="Language", view_type="Form")
        self.assertNotIn("instance", hydrated[0]["properties"])

    async def test_explicit_instance_declaration_wins(self):
        # A classmethod that reads `active_ids` out of its context IS a selection action, and
        # no signature can say so — the view's own declaration stays authoritative both ways.
        arch = [
            {
                "type": "actionButton",
                "anchor": "a",
                "properties": {"method": "name_search", "instance": True},
            },
            {
                "type": "actionButton",
                "anchor": "b",
                "properties": {"method": "action_load_translations", "instance": False},
            },
        ]
        hydrated, _ = await process_views(arch, view_model="Language", view_type="List")
        self.assertTrue(hydrated[0]["properties"]["instance"])
        self.assertFalse(hydrated[1]["properties"]["instance"])
