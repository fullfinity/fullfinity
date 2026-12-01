# SPDX-License-Identifier: Apache-2.0
"""An action written for ONE record, run on a selection: each record stands on its own, the run
fits in requests the server can finish, and it ends with one summary.

Before, /api/execute looped and let the first refusal raise: everything already done for the
selection was rolled back with it, the user saw one error and could not tell the rest had been
undone too, and a selection too large for one request was cut off by the timeout with the same
result and no message at all. See `_run_on_each` in engine/api/api.py.
"""

from types import SimpleNamespace

from fastapi import HTTPException

from fullfinity.engine.api import api
from fullfinity.engine.api.api import execute_method
from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase

SEEN = []


class _Req:
    def __init__(self, payload):
        self._payload = payload
        self.url = SimpleNamespace(path="/api/execute")

    async def json(self):
        return self._payload


class TestActionSelectionRounds(TestCase):
    async def setUp(self):
        await super().setUp()
        self.admin = await self.ensure_admin_user()
        self.act_as(self.admin)
        SEEN.clear()
        Contact = get_model("Contact")

        async def probe_refuse_b(self):
            # Writes first, then refuses: the refusal must take its own write with it.
            await self.update(job_position="handled")
            if self.name.endswith("B"):
                raise UserError("Not this one.")
            SEEN.append(self.id)

        async def probe_bug(self):
            raise RuntimeError("a bug, not a refusal")

        for probe in (probe_refuse_b, probe_bug):
            Contact.client_callable(probe)
        Contact.probe_refuse_b = probe_refuse_b
        Contact.probe_bug = probe_bug
        self.Contact = Contact
        self.contacts = [(await Contact.create(name=f"Rounds {x}"))[0] for x in "ABC"]
        self.ids = [c.id for c in self.contacts]
        self._budget = api.ROUND_SECONDS
        self.addCleanup(lambda: setattr(api, "ROUND_SECONDS", self._budget))

    async def _run(self, method, payload):
        return await execute_method("Contact", method, request=_Req(payload))

    async def _functions(self):
        rows = await self.Contact.filter(id__in=self.ids).order_by("id ASC").all()
        return [r.job_position or "" for r in rows]

    async def test_a_refused_record_does_not_undo_the_others(self):
        response = await self._run("probe_refuse_b", {"ids": self.ids, "request_body": {}})
        result = response["result"]
        self.assertEqual(result["type"], "notify")
        self.assertEqual(result["color"], "orange")
        self.assertIn("2 of 3", result["message"])
        self.assertIn("Not this one.", result["message"])
        self.assertIn("Rounds B", result["message"], "the summary names what was refused")
        self.assertEqual(SEEN, [self.ids[0], self.ids[2]])
        self.assertEqual(await self._functions(), ["handled", "", "handled"],
                         "the refused record's own write must be rolled back, and only it")

    async def test_a_run_too_long_for_one_request_continues_in_rounds(self):
        api.ROUND_SECONDS = 0   # every round stops after one record
        first = (await self._run("probe_refuse_b", {"ids": self.ids, "request_body": {}}))["result"]
        self.assertEqual((first["type"], first["processed"], first["total"]), ("continue", 1, 3))
        second = (await self._run("probe_refuse_b", {"continue": first["token"]}))["result"]
        self.assertEqual((second["type"], second["processed"]), ("continue", 2))
        last = (await self._run("probe_refuse_b", {"continue": first["token"]}))["result"]
        self.assertEqual(last["type"], "notify")
        self.assertIn("2 of 3", last["message"], "the summary covers every round, not the last")
        self.assertEqual(SEEN, [self.ids[0], self.ids[2]])
        with self.assertRaises(UserError):
            await self._run("probe_refuse_b", {"continue": first["token"]})

    async def test_a_run_belongs_to_whoever_started_it(self):
        api.ROUND_SECONDS = 0
        first = (await self._run("probe_refuse_b", {"ids": self.ids, "request_body": {}}))["result"]
        other = (await get_model("User").create(
            name="Someone Else", email="someone.else.rounds@example.com"))[0]
        self.act_as(other)
        with self.assertRaises(HTTPException) as ctx:
            await self._run("probe_refuse_b", {"continue": first["token"]})
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_everything_done_says_so(self):
        response = await self._run("probe_refuse_b", {"ids": [self.ids[0], self.ids[2]], "request_body": {}})
        self.assertEqual(response["result"]["color"], "green")
        self.assertIn("all 2", response["result"]["message"])

    async def test_one_record_still_answers_with_its_refusal(self):
        with self.assertRaises(UserError):
            await self._run("probe_refuse_b", {"ids": [self.ids[1]], "request_body": {}})

    async def test_a_bug_is_not_collected_as_a_refusal(self):
        with self.assertRaises(RuntimeError):
            await self._run("probe_bug", {"ids": self.ids, "request_body": {}})
