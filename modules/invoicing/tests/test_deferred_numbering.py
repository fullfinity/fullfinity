# SPDX-License-Identifier: Apache-2.0
"""Numbers taken at the end of the transaction (engine/numbering.py) — gap-free, unique, and
copies carry the real number.

Inside a request the number is not taken where the code asks for it: the column holds a
placeholder and the number is taken just before commit, so the series lock is held for that
moment only. Tests run outside a request, so these turn deferral on exactly as a request does
and then take what is owed, as the commit would.

Run: ./fullfinity-server -c config.yaml test --module invoicing -k test_deferred_numbering
"""
import re

from fullfinity.engine.base import InternalError, as_company, elevate, get_model, savepoint
from fullfinity.engine.context import elevate_ctx, env_ctx
from fullfinity.engine.numbering import MARK, after_numbering, is_pending, take_owed_numbers

from fullfinity.modules.invoicing.tests.test_invoicing_comprehensive import InvoicingTestBase


def _tail(number):
    return int(re.search(r"(\d+)\D*$", number).group(1))


class TestDeferredNumbering(InvoicingTestBase):
    async def setUp(self):
        await super().setUp()
        self.env = env_ctx.get()
        self.env.defer_numbering = True

    async def tearDown(self):
        self.env.defer_numbering = False
        self.env._pending_numbers.clear()
        self.env._numbering_copies.clear()
        self.env._after_numbering.clear()
        self.env._issued_numbers.clear()
        await super().tearDown()

    async def _reload(self, doc):
        return await get_model("FinancialDocument").filter(id=doc.id).prefetch_related("entry").first()

    async def test_numbers_wait_for_the_commit_then_run_on_without_a_gap(self):
        first, second = await self.create_invoice(), await self.create_invoice()
        await first.post()
        await second.post()
        self.assertTrue(is_pending((await self._reload(first)).number),
                        "taken where the code asked — the lock would be held to commit")

        await take_owed_numbers(self.env)

        a, b = await self._reload(first), await self._reload(second)
        self.assertFalse(is_pending(a.number) or is_pending(b.number))
        self.assertEqual(_tail(b.number), _tail(a.number) + 1, "the series skipped or repeated")

    async def test_a_copy_made_in_the_same_request_carries_the_real_number(self):
        doc = await self.create_invoice()
        await doc.post()  # posting writes the document's number onto its entry's reference
        await take_owed_numbers(self.env)

        doc = await self._reload(doc)
        self.assertEqual(doc.entry.reference, doc.number)
        self.assertNotIn(MARK, doc.entry.reference or "")

    async def test_a_document_undone_by_a_savepoint_leaves_no_gap(self):
        kept_before = await self.create_invoice()
        await kept_before.post()
        try:
            async with savepoint():
                undone = await self.create_invoice()
                await undone.post()
                raise RuntimeError("the user's save failed")
        except RuntimeError:
            pass
        kept_after = await self.create_invoice()
        await kept_after.post()

        await take_owed_numbers(self.env)

        a, b = await self._reload(kept_before), await self._reload(kept_after)
        self.assertEqual(_tail(b.number), _tail(a.number) + 1,
                         "the number of a document that was never saved was spent")

    async def test_work_waiting_for_the_number_sees_it(self):
        doc = await self.create_invoice()
        await doc.post()
        seen = []

        async def read_it():
            seen.append((await self._reload(doc)).number)

        await after_numbering(read_it)
        self.assertEqual(seen, [], "ran before the number existed")
        await take_owed_numbers(self.env)
        self.assertEqual(len(seen), 1)
        self.assertFalse(is_pending(seen[0]))

    async def test_work_waiting_for_the_number_runs_as_the_code_that_asked_for_it(self):
        """The numbers are taken just before commit, after a route's `with elevate():` has
        closed. Run bare there, a customer's storage purchase was charged and then refused its
        own receipt ("not allowed to view User records"), rolling the paid invoice back."""
        doc = await self.create_invoice()
        await doc.post()
        seen = {}

        async def note():
            seen["elevated"] = elevate_ctx.get()
            seen["company"] = self.env.company_id

        unelevated = elevate_ctx.set(False)   # as a request is, outside its `with elevate()`
        try:
            with elevate(), as_company(doc.company_id):
                await after_numbering(note)
            self.assertEqual(seen, {}, "it waits for the number")
            await take_owed_numbers(self.env)
            self.assertFalse(elevate_ctx.get(), "the caller's elevation does not leak past it")
        finally:
            elevate_ctx.reset(unelevated)
        self.assertEqual(seen, {"elevated": True, "company": doc.company_id})

    async def test_a_placeholder_nothing_owes_never_commits(self):
        doc = await self.create_invoice()
        await doc.post()
        stray = MARK + "000000000000000"
        await (await self._reload(doc)).update(reference=f"see {stray}")
        with self.assertRaises(InternalError):
            await take_owed_numbers(self.env)

    async def test_outside_a_request_a_placeholder_is_refused_at_the_write(self):
        self.env.defer_numbering = False
        doc = await self.create_invoice()
        with self.assertRaises(InternalError):
            await doc.update(reference=MARK + "000000000000000")

    async def test_a_message_a_button_composes_carries_the_real_number(self):
        """A reply is encoded before the commit takes the numbers. A record serialized into it
        is corrected by `serialize`; a message the method wrote itself is not a record, and
        reached the user as "Posted ⧗3f2a…" until /api/execute took the numbers first."""
        from unittest import mock

        from fullfinity.engine.api.api import execute_method

        class _Request:
            def __init__(self, body):
                self._body = body

            async def json(self):
                return self._body

        doc = await self.create_invoice()

        async def post_and_say(record):
            await record.post()
            return {"type": "notify", "message": f"Posted {record.number}."}

        with mock.patch.object(get_model("FinancialDocument"), "action_send_invoice", post_and_say):
            response = await execute_method("FinancialDocument", "action_send_invoice",
                                            request=_Request({"ids": [doc.id]}))

        message = response["result"]["message"]
        self.assertNotIn(MARK, message)
        self.assertEqual(message, f"Posted {(await self._reload(doc)).number}.")
