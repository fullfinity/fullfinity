# SPDX-License-Identifier: Apache-2.0
"""The independent exchange-difference proof (tests/book_proofs.py `proof_fx_realisation`) —
itself proven, on a dinar company (three decimals).

A euro invoice booked at 0.4105 (1.00 EUR = 0.411 BHD on the receivable) is paid in two
halves at that same rate: each half clears round(0.50 × 0.4105) = 0.205, so 1 fils is left
on the receivable when the euros are all paid, and the product books it as a realised
exchange loss when the second payment closes the document. The proof must rebuild exactly
that — 0.000 on the first payment, −0.001 on the second — and find nothing; and it must
report the settlement once the posted loss line is moved by a single fils. (It used to
model no residue, compare within half a cent, and print at two decimals.)

Run:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_fx_realisation_proof
"""
import importlib.util
import os
import sys
from datetime import date, timedelta

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.context import env_ctx

from fullfinity.modules.invoicing.tests.test_foreign_settlement_residue import RATE, ForeignSettlementBase


def _book_proofs():
    """tests/book_proofs.py, loaded once under its own name (the simulation imports it as
    `book_proofs` too — loading it again under a second name would make two copies)."""
    module = sys.modules.get("book_proofs")
    if module is None:
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
        here = os.path.join(root, "tests")
        if here not in sys.path:
            sys.path.insert(0, here)  # its companions (book_proofs_math, sim_compat) import by name
        spec = importlib.util.spec_from_file_location("book_proofs", os.path.join(here, "book_proofs.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules["book_proofs"] = module
        spec.loader.exec_module(module)
    return module


class TestFxRealisationProof(ForeignSettlementBase):
    async def _settle(self):
        # The proof reads rates from the rate table, never from the documents.
        await get_model("CurrencyRate").create(
            currency=self.eur.id, company=self.company.id, date=date.today() - timedelta(days=30), rate=RATE,
        )
        with as_company(self.company.id):
            invoice = await self._invoice()
            await self._pay(invoice, 0.5)
            await self._pay(invoice, 0.5)
        return invoice

    async def _prove(self):
        company = await get_model("Company").filter(id=self.company.id).prefetch_related("currency").first()
        with as_company(company.id):
            return await _book_proofs().proof_fx_realisation(company, date.today(), True)

    async def test_the_residue_closing_a_document_is_rebuilt_exactly(self):
        await self._settle()
        loss = await get_model("JournalEntryLine").filter(account=self.loss.id).all()
        self.assertEqual([round(l.debit - l.credit, 6) for l in loss], [0.001])  # the product booked it
        self.assertEqual(await self._prove(), [])

    async def test_a_fils_off_on_the_posted_difference_is_reported(self):
        await self._settle()
        loss = await get_model("JournalEntryLine").filter(account=self.loss.id).first()
        await env_ctx.get().execute_sql(
            "UPDATE journalentryline SET debit = debit + 0.001 WHERE id = $1", loss.id
        )
        found = await self._prove()
        self.assertEqual(len(found), 1, found)
        item = found[0]
        self.assertEqual(item["proof"], "fx_realisation")
        self.assertIn("payment", item["subject"])
        self.assertEqual((item["first"], item["second"]), (-0.001, -0.002))
        # Printed at the dinar's precision: a fils difference is visible, not "0.00".
        self.assertIn("(diff 0.001)", _book_proofs().format_item(item))


class TestFxRealisationProofOverClearing(TestFxRealisationProof):
    """The parts rounding UP (two halves at 0.4113 clear 0.206 + 0.206 of a 0.411 receivable):
    the closing payment books the extra fils as exchange gain, and the proof — which rebuilds
    the closing settlement as round(F × r_payment) − (B − ΣC before) — agrees."""

    async def _settle(self):
        await get_model("CurrencyRate").create(
            currency=self.eur.id, company=self.company.id, date=date.today() - timedelta(days=30), rate=0.4113,
        )
        with as_company(self.company.id):
            invoice = await self._invoice(rate=0.4113)
            await self._pay(invoice, 0.5, rate=0.4113)
            await self._pay(invoice, 0.5, rate=0.4113)
        return invoice

    async def test_the_residue_closing_a_document_is_rebuilt_exactly(self):
        await self._settle()
        gain = await get_model("JournalEntryLine").filter(account=self.gain.id).all()
        self.assertEqual([round(l.credit - l.debit, 6) for l in gain], [0.001])
        self.assertEqual(await self._prove(), [])

    async def test_a_fils_off_on_the_posted_difference_is_reported(self):
        await self._settle()
        gain = await get_model("JournalEntryLine").filter(account=self.gain.id).first()
        await env_ctx.get().execute_sql(
            "UPDATE journalentryline SET credit = credit + 0.001 WHERE id = $1", gain.id
        )
        found = await self._prove()
        self.assertEqual(len(found), 1, found)
        self.assertEqual((found[0]["first"], found[0]["second"]), (0.001, 0.002))



class TestFxRealisationProofAppliedPayments(TestFxRealisationProofOverClearing):
    """The over-clearing reached by money received on its own and APPLIED to the invoice
    later (two posted payments): the proof traces each payment through its matches to the
    invoice, rebuilds the closing one with the same clearance rule, and finds nothing
    "belonging to no settlement"."""

    async def _settle(self):
        from fullfinity.modules.invoicing.tests.test_foreign_settlement_residue import TestAppliedPaymentResidue

        await get_model("CurrencyRate").create(
            currency=self.eur.id, company=self.company.id, date=date.today() - timedelta(days=30), rate=0.4113,
        )
        with as_company(self.company.id):
            invoice = await self._invoice(rate=0.4113)
            for _half in range(2):
                payment = await TestAppliedPaymentResidue._posted_payment(self, 0.5, 0.4113)
                await payment.apply_to_document(invoice)
        return invoice
