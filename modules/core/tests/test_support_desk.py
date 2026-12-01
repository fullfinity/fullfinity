# SPDX-License-Identifier: Apache-2.0
"""The installation's side of the Support tab: what it tells fullfinity.com, and how it reports
what fullfinity.com said.

Nothing here decides who may ask for help — that is answered on fullfinity.com from the licence.
What is pinned is the part only the installation knows: the signed-in person (and whether they
administer this installation), the installation itself (version, apps, database, screen), and
that the "?" menu always opens with a reason it can put into words, whatever the answer was.
"""

from unittest import mock

from fullfinity.engine.api.api import execute_method
from fullfinity.engine.base import UserError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.vendor_service import VendorServiceError

_POST = "fullfinity.modules.core.models.support_desk.post"


class _Req:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


async def _call(method, **kwargs):
    """Through /api/execute, exactly as the Support tab calls it — never the method directly.
    Calling it on the class is a different path (a transient model's method is run on an
    instance the endpoint builds), and that difference is how a tab that could never load
    passed every test here once."""
    response = await execute_method("SupportDesk", method, request=_Req({"ids": [], "request_body": kwargs}))
    return response["result"]


class TestSupportDesk(TestCase):
    async def setUp(self):
        await super().setUp()
        self.act_as(await self.ensure_admin_user())
        self.store = self.env.valstore("core")
        await self.store.delete(f"support_status:{self.env.user_id}", "support_outage", "support_outage_streak")

    async def test_an_unlicensed_installation_reads_as_unlicensed_and_never_raises(self):
        refused = VendorServiceError("no licence", error="unlicensed")
        with mock.patch(_POST, mock.AsyncMock(side_effect=refused)):
            status = await _call("support_status")
        self.assertEqual(status, {"available": False, "reason": "unlicensed", "unread": 0})

    async def test_an_outage_holds_every_poll_off_for_a_growing_while(self):
        """An offline installation must not make an outbound call per poll per tab: once
        fullfinity.com cannot be reached, polls are answered "unreachable" without asking, for
        2, then 5, then 15 minutes."""
        down = VendorServiceError("fullfinity.com could not be reached")
        post = mock.AsyncMock(side_effect=down)
        waits = []
        with mock.patch(_POST, post):
            for _ in range(4):
                first = await _call("support_status")
                self.assertEqual(first["reason"], "unreachable")
                await _call("support_status")          # held off: no second outbound call
                waits.append(await self.store.ttl("support_outage"))
                await self.store.delete("support_outage")    # the wait runs out
        self.assertEqual(post.await_count, 4)
        self.assertTrue(110 <= waits[0] <= 120 and 290 <= waits[1] <= 300, waits)
        self.assertTrue(all(890 <= w <= 900 for w in waits[2:]), waits)

    async def test_a_server_error_is_an_outage_too(self):
        failing = VendorServiceError("fullfinity.com answered 502", status_code=502)
        post = mock.AsyncMock(side_effect=failing)
        with mock.patch(_POST, post):
            await _call("support_status")
            await _call("support_status")
        self.assertEqual(post.await_count, 1)

    async def test_opening_the_tab_asks_past_the_outage_and_an_answer_ends_it(self):
        down = VendorServiceError("fullfinity.com could not be reached")
        with mock.patch(_POST, mock.AsyncMock(side_effect=down)):
            await _call("support_status")
        post = mock.AsyncMock(return_value={"requests": [], "unread": 1})
        with mock.patch(_POST, post):
            status = await _call("support_status", fresh=True)
            await _call("support_status")              # the dot now reads the remembered answer
        self.assertEqual(status, {"available": True, "reason": None, "unread": 1})
        self.assertEqual(post.await_count, 1)
        self.assertFalse(await self.store.exists("support_outage"))
        self.assertFalse(await self.store.exists("support_outage_streak"))

    async def test_opening_the_tab_asks_past_a_remembered_answer(self):
        post = mock.AsyncMock(return_value={"requests": [], "unread": 0})
        with mock.patch(_POST, post):
            await _call("support_status")
            await _call("support_status", fresh=True)
        self.assertEqual(post.await_count, 2)

    async def test_an_unrecognised_refusal_is_one_persons_and_is_remembered_briefly(self):
        refused = VendorServiceError("Not allowed.", error="forbidden", status_code=403)
        post = mock.AsyncMock(side_effect=refused)
        with mock.patch(_POST, post):
            status = await _call("support_status")
            await _call("support_status")
        self.assertEqual(status["reason"], "unreachable")
        self.assertEqual(post.await_count, 1)
        self.assertFalse(await self.store.exists("support_outage"))

    async def test_the_answer_is_reused_until_something_changes(self):
        post = mock.AsyncMock(return_value={"requests": [], "unread": 2})
        with mock.patch(_POST, post):
            first = await _call("support_status")
            await _call("support_status")
        self.assertEqual(first, {"available": True, "reason": None, "unread": 2})
        self.assertEqual(post.await_count, 1)

    async def test_a_request_carries_the_person_and_the_installation(self):
        post = mock.AsyncMock(return_value={"request": {"id": 5}, "messages": []})
        with mock.patch(_POST, post):
            await _call(
                "raise_request", subject="VAT", description="Box 6", kind="Billing", urgent=True,
                app="Invoicing", screen="/app/invoicing/3",
            )
        path, body = post.await_args.args
        self.assertEqual(path, "/api/support/raise")
        self.assertEqual(body["kind"], "Billing")
        self.assertTrue(body["urgent"])
        self.assertEqual(body["person"]["email"], self.env.user.email)
        self.assertIn("is_admin", body["person"])
        context = body["context"]
        self.assertEqual(context["database"], self.env.db_name)
        self.assertEqual(context["screen"], "/app/invoicing/3")
        self.assertIn("core", context["apps"])
        self.assertTrue(context["version"])

    async def test_an_unknown_kind_is_refused_before_anything_is_sent(self):
        post = mock.AsyncMock()
        with mock.patch(_POST, post), self.assertRaises(Exception):
            await _call("raise_request", subject="x", description="y", kind="Other")
        post.assert_not_awaited()

    async def test_a_refusal_reaches_the_person_in_fullfinity_coms_words(self):
        refused = VendorServiceError("This request could not be found.", error="not_found")
        with mock.patch(_POST, mock.AsyncMock(side_effect=refused)), self.assertRaises(UserError) as caught:
            await _call("open_request", request_id=4)
        self.assertIn("This request could not be found.", str(caught.exception))

    async def test_every_method_the_tab_calls_is_reachable(self):
        """Each method the frontend names, through the endpoint, answering rather than failing."""
        post = mock.AsyncMock(return_value={"requests": [], "unread": 0, "request": {"id": 1}, "messages": []})
        with mock.patch(_POST, post):
            for method, kwargs in (
                ("support_status", {}), ("list_requests", {}), ("open_request", {"request_id": 1}),
                ("raise_request", {"subject": "s", "description": "d"}),
                ("answer_request", {"request_id": 1, "message": "m"}),
            ):
                self.assertIsNotNone(await _call(method, **kwargs), method)
