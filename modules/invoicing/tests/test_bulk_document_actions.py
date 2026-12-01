# SPDX-License-Identifier: Apache-2.0
"""Post, Cancel and Reset to Draft on a selection of invoices from the list.

Each runs the document's own button for every selected document. A document that can't take
it — a draft with no lines, one already cancelled — is reported and left as it is, and every
other document in the selection still gets it (see `_run_on_each` in engine/api/api.py).

Run: ./fullfinity-server -c config.yaml test --module invoicing -k test_bulk_document_actions
"""
from datetime import date, timedelta
from types import SimpleNamespace

from fullfinity.engine.api.api import execute_method
from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests.test_payment_workflow import PaymentTestBase


class _Req:
    def __init__(self, payload):
        self._payload = payload
        self.url = SimpleNamespace(path="/api/execute")

    async def json(self):
        return self._payload


class TestBulkDocumentActions(PaymentTestBase):
    async def _draft(self, with_line=True):
        Doc = get_model("FinancialDocument")
        doc = (await Doc.create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company.id, currency=self.usd.id, date=date.today(),
            due_date=date.today() + timedelta(days=30)))[0]
        if with_line:
            await doc.update(lines=[["create", {
                "description": "Bulk", "quantity": 1.0, "unit_price": 100.0,
                "account": self.income_account.id}]])
        return doc

    async def _run(self, method, ids):
        # As an invoicing clerk would click it: their access, their company.
        clerk = await self.role_user("invoicing_user")
        await clerk.update(default_company=self.company.id)
        async with self.act_as_role("invoicing_user"):
            response = await execute_method("FinancialDocument", method,
                                            request=_Req({"ids": ids, "request_body": {}}))
        return response["result"]

    async def _states(self, ids):
        docs = await get_model("FinancialDocument").filter(id__in=ids).order_by("id ASC").all()
        return [d.state for d in docs]

    async def test_posting_a_selection_posts_every_draft_that_can_be(self):
        docs = [await self._draft(), await self._draft(with_line=False), await self._draft()]
        ids = [d.id for d in docs]
        result = await self._run("post", ids)
        self.assertEqual(await self._states(ids), ["Posted", "Draft", "Posted"], result["message"])
        self.assertIn("2 of 3", result["message"])
        self.assertIn("at least one line", result["message"])

    async def test_posting_again_reports_the_ones_already_posted(self):
        ids = [(await self._draft()).id, (await self._draft()).id]
        await self._run("post", ids)
        result = await self._run("post", ids)
        self.assertIn("0 of 2", result["message"])
        self.assertEqual(result["color"], "red")
        self.assertEqual(await self._states(ids), ["Posted", "Posted"])

    async def test_cancel_then_reset_a_selection(self):
        ids = [(await self._draft()).id, (await self._draft()).id]
        await self._run("post", ids)
        result = await self._run("cancel", ids)
        self.assertEqual(result["color"], "green", result["message"])
        self.assertEqual(await self._states(ids), ["Cancelled", "Cancelled"])
        entries = await get_model("FinancialDocument").filter(id__in=ids).prefetch_related("entry").all()
        self.assertTrue(all(d.entry.state == "Cancelled" for d in entries),
                        "cancelling a selection reverses each document's books, as the form does")
        again = await self._run("cancel", ids)
        self.assertIn("already cancelled", again["message"])
        await self._run("reset", ids)
        self.assertEqual(await self._states(ids), ["Draft", "Draft"])
