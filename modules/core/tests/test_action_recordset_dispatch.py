# SPDX-License-Identifier: Apache-2.0
"""How /api/execute dispatches an action is DECIDED BY ITS DECLARATION.

  * `async def action_x(self)`        — one record. Called once per selected id.
  * `async def action_x(cls, records)` — the whole set. Called ONCE with all of them.

The second half is what these tests pin. Before it existed the endpoint looped for every
action, so a method whose signature said `records` was handed a one-record list N times: N
fetches, N approval queries, N single-row writes from a body written to do one bulk write —
and, because the loop keeps only the LAST return value, whatever the action returned for the
other N-1 records was discarded. That is why a report/wizard/notify raised from a multi-select
button reported a single record, and why such actions had to no-op every invocation but the
last to work at all.

There is deliberately no flag: an author who wrote the plural already said what they meant.
"""

from fastapi import HTTPException
from types import SimpleNamespace

from fullfinity.engine.action_builder import _method_needs_records
from fullfinity.engine.api.api import execute_method
from fullfinity.engine.base import get_model
from fullfinity.engine.models import is_recordset_method
from fullfinity.engine.testing import TestCase

# What each probe action saw, appended per invocation: (style, tuple-of-ids).
SEEN = []


class _Req:
    """The parts of Request the endpoint reads."""

    def __init__(self, payload):
        self._payload = payload
        self.url = SimpleNamespace(path="/api/execute")

    async def json(self):
        return self._payload


class TestRecordsetActionDispatch(TestCase):
    async def setUp(self):
        await super().setUp()
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        SEEN.clear()

        Contact = get_model("Contact")

        async def probe_set_action(cls, records):
            SEEN.append(("set", tuple(r.id for r in records)))
            return {"type": "notify", "message": f"{len(records)} handled"}

        async def probe_record_action(self):
            SEEN.append(("record", (self.id,)))
            return {"type": "notify", "message": "one handled"}

        async def probe_hybrid_action(cls, records):
            SEEN.append(("hybrid", tuple(r.id for r in records)))

        # Registered the way a module declares them, so the metaclass/descriptor machinery
        # the detector reads is the real one: a bare `cls`-first method is promoted to a
        # classmethod, and `@Model.method` wraps it in the hybrid descriptor.
        # Declared client-callable, as any action a client reaches /api/execute with must be.
        for probe in (probe_set_action, probe_record_action, probe_hybrid_action):
            Contact.client_callable(probe)
        Contact.probe_set_action = classmethod(probe_set_action)
        Contact.probe_record_action = probe_record_action
        Contact.probe_hybrid_action = get_model("Contact").method(probe_hybrid_action)
        self.Contact = Contact

        self.contacts = []
        for name in ("Dispatch A", "Dispatch B", "Dispatch C"):
            self.contacts.append(await Contact.create(name=name))
        self.ids = [c.id for c in self.contacts]

    async def _run(self, method_name, ids):
        return await execute_method("Contact", method_name, request=_Req({"ids": ids, "request_body": {}}))

    # ---------------------------------------------------------------- dispatch
    async def test_set_action_is_called_once_with_every_record(self):
        await self._run("probe_set_action", self.ids)
        self.assertEqual(len(SEEN), 1, f"a (cls, records) action must be invoked once, got {SEEN}")
        self.assertEqual(SEEN[0], ("set", tuple(self.ids)))

    async def test_record_action_is_still_called_once_per_record(self):
        await self._run("probe_record_action", self.ids)
        self.assertEqual([style for style, _ in SEEN], ["record", "record", "record"])
        self.assertEqual([ids[0] for _, ids in SEEN], self.ids)

    async def test_set_action_result_covers_the_whole_selection(self):
        """The defect this fixes: N-1 return values used to be thrown away, so a
        multi-select action could only ever report one record."""
        response = await self._run("probe_set_action", self.ids)
        self.assertEqual(response["result"]["message"], "3 handled")

    async def test_records_arrive_in_the_order_they_were_selected(self):
        reversed_ids = list(reversed(self.ids))
        await self._run("probe_set_action", reversed_ids)
        self.assertEqual(SEEN[0][1], tuple(reversed_ids))

    async def test_a_missing_id_is_404_and_nothing_runs(self):
        """A set action must not silently act on a subset of what was selected."""
        with self.assertRaises(HTTPException) as ctx:
            await self._run("probe_set_action", self.ids + [99_999_999])
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(SEEN, [], "the action ran despite an unresolvable id")

    async def test_set_action_with_nothing_selected_names_the_missing_step(self):
        """`records` cannot be nothing. Both declarations answer an empty selection the same
        way — the user's next step, not a traceback."""
        from fullfinity.engine.base import UserError

        with self.assertRaises(UserError) as ctx:
            await self._run("probe_set_action", [])
        self.assertIn("Select at least one record", str(ctx.exception))
        self.assertEqual(SEEN, [])

    # ---------------------------------------------------------------- detection
    def test_declaration_decides_and_a_class_level_rpc_is_not_a_set_action(self):
        self.assertTrue(is_recordset_method(self.Contact, "probe_set_action"))
        self.assertFalse(is_recordset_method(self.Contact, "probe_record_action"))
        # `(cls, records)` is the signal — not merely being a classmethod. A class-level RPC
        # takes no records and must keep running with nothing selected.
        self.assertFalse(is_recordset_method(get_model("Module"), "refresh_license"))
        self.assertFalse(is_recordset_method(self.Contact, "no_such_method"))

    async def test_model_method_decorated_actions_dispatch_as_a_set(self):
        """The shipped set actions almost all use @Model.method, whose descriptor hides the
        real signature behind a dispatch closure — it has to be read off the descriptor, not
        through getattr, or every one of them silently stays on the per-record loop."""
        self.assertTrue(is_recordset_method(self.Contact, "probe_hybrid_action"))
        await self._run("probe_hybrid_action", self.ids)
        self.assertEqual(SEEN, [("hybrid", tuple(self.ids))])

    def test_a_set_action_button_is_marked_as_needing_a_selection(self):
        """The toolbar withholds a selection-bound button until rows are ticked, and it asks
        the same helper the dispatcher does — so the two cannot disagree about which buttons
        have records to act on."""
        self.assertTrue(_method_needs_records("Contact", "probe_set_action"))
        self.assertTrue(_method_needs_records("Contact", "probe_hybrid_action"))
        self.assertTrue(_method_needs_records("Contact", "probe_record_action"))
        self.assertFalse(_method_needs_records("Module", "refresh_license"))
