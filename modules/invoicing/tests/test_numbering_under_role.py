# SPDX-License-Identifier: Apache-2.0
"""A document takes its number as the USER who posts it — not as an administrator.

Numbering asks two questions of the database: which series does this document number
from, and what has that series already issued. Neither is the acting user's to answer.
A billing user has no read on `Sequence` — they never open one — and the documents
themselves can be narrowed by a record rule, so asking as that user either fails outright
or reads a highest that is not the company's.

Every other test in this module runs inside the harness's ambient `elevate()`, which is
precisely why neither failure was visible: posting an invoice as an administrator answers
both questions with full sight.
"""

from fullfinity.engine.base import get_model

from fullfinity.modules.invoicing.tests.test_invoicing_comprehensive import (
    InvoicingTestBase,
)


class TestNumberingUnderRole(InvoicingTestBase):
    async def _billing_user(self):
        """The acting billing user, working in the company the fixtures belong to.

        `act_as_role` pins the actor's company selection to their own default company,
        and company isolation is not lifted by elevation — so without this the posting
        reads nothing of the document's company and fails on an empty journal entry,
        long before it reaches anything about numbering.
        """
        user = await self.role_user("invoicing_user")
        await user.update(default_company=self.company.id)
        return user

    async def test_a_billing_user_can_post_and_be_numbered(self):
        """Posting resolves the journal's series and derives from it, both elevated."""
        doc = await self.create_invoice()
        self.assertFalse(doc.number, "a draft must not already carry a number")

        await self._billing_user()
        async with self.act_as_role("invoicing_user"):
            await doc.post()

        posted = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertTrue(
            posted.number,
            "posting as a billing user left the document without a number",
        )
        self.assertEqual(posted.state, "Posted")

    async def test_a_billing_user_can_post_a_taxed_invoice(self):
        """Posting checks each tax's distribution lines — configuration the billing user
        reads but never edits. Without read on them, every taxed invoice they posted was
        refused with "must have distribution lines configured"."""
        doc = await self.create_invoice(taxes=[self.tax_10_exclusive])

        await self._billing_user()
        async with self.act_as_role("invoicing_user"):
            await doc.post()

        posted = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertEqual(posted.state, "Posted")
        self.assertGreater(posted.total_tax, 0)

    async def test_two_users_do_not_receive_the_same_number(self):
        """The second post must continue the series, not restart it."""
        first = await self.create_invoice()
        second = await self.create_invoice()

        await self._billing_user()
        async with self.act_as_role("invoicing_user"):
            await first.post()
            await second.post()

        Document = get_model("FinancialDocument")
        a = await Document.filter(id=first.id).first()
        b = await Document.filter(id=second.id).first()
        self.assertNotEqual(
            a.number, b.number,
            "both documents were issued the same number",
        )


class TestSharedNumberingSeries(InvoicingTestBase):
    """Two journals may be pointed at ONE numbering sequence — that is one series.

    Nothing stops a company giving a second bank account the same payment series, and
    when it does, both journals number from the same run. Scoping the numbering to the
    journal would have made each read only its own documents, so both would take the
    same value and the second to post would die on `(company, number)`. The scope is the
    company — the boundary the constraint is keyed on — and the series is expressed by
    the prefix, which is also what the numbering lock keys on.
    """

    async def test_two_journals_on_one_sequence_share_a_run(self):
        Journal = get_model("Journal")
        Document = get_model("FinancialDocument")

        second = (await Journal.create(
            name="Sales Journal - Shared Series",
            type="Sale",
            default_account=self.receivable_account.id,
            company=self.company.id,
            currency=self.usd.id,
            # Deliberately the SAME series as `sale_journal`.
            numbering_sequence=self.sale_sequence.id,
            reversal_numbering_sequence=self.reversal_sequence.id,
        ))[0]

        on_a = await self.create_invoice()
        on_b = await self.create_invoice()
        await on_b.update(journal=second.id)

        await on_a.post()
        await on_b.post()

        a = await Document.filter(id=on_a.id).first()
        b = await Document.filter(id=on_b.id).first()
        self.assertTrue(a.number and b.number, "a posted document must carry a number")
        self.assertNotEqual(
            a.number, b.number,
            "two journals sharing one sequence were issued the same number",
        )


class TestNumberingReadsOnlyNumbers(InvoicingTestBase):
    """Deriving the next number reads the issued NUMBERS, never the documents.

    It used to load up to 200 posted documents to read one string off each, and loading a
    document computes its calculated fields — outstanding credits, payment history. That was
    over a second per post, inside the lock every other post in the series waits on: twenty
    people posting at once each waited six seconds, and it grew with every invoice issued.
    """

    async def test_posting_computes_nothing_on_the_documents_already_posted(self):
        from unittest import mock

        for _ in range(3):
            await (await self.create_invoice()).post()
        doc = await self.create_invoice()

        Document = get_model("FinancialDocument")
        original = Document.compute_payment_history
        seen = []

        async def counting(records):
            seen.extend(r.id for r in records)
            return await original(records)

        with mock.patch.object(Document, "compute_payment_history", counting):
            await doc.post()

        others = sorted(set(seen) - {doc.id})
        self.assertEqual(others, [], "numbering loaded documents already posted to read their numbers")
