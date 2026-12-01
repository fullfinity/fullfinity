# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Guard: a deferral's entries change only through the deferral (and its source document).

Cancel Entry on a recognition or the reclassification took it out of the ledger while the
deferral still counted it recognized, leaving the deferral account and the P&L with
balances nothing stood behind.

Run: ./fullfinity-server -c config.yaml test --module accounting_deferred -k test_deferred_entry_owned
"""
from fullfinity.engine.base import get_model, UserError
from fullfinity.enterprise.accounting_deferred.tests.test_deferred import DeferredDocumentBase


class DeferredEntryOwnedTest(DeferredDocumentBase):
    async def test_entries_refused_and_cancelled_with_the_source_document(self):
        JE = get_model("JournalEntry")
        invoice = await self._posted(amount=1200.0)
        deferral = await self._defer(invoice, periods=2)
        deferral = await get_model("DeferredEntry").filter(id=deferral.id).prefetch_related("lines").first()
        entry_ids = [deferral.reclass_entry_id] + [
            line.journal_entry_id for line in deferral.lines if line.journal_entry_id
        ]
        self.assertEqual(len(entry_ids), 3)
        for entry_id in entry_ids:
            entry = await JE.filter(id=entry_id).first()
            self.assertEqual(entry.owner_count, 1)
            with self.assertRaises(UserError):
                await entry.action_cancel()
            self.assertEqual((await JE.filter(id=entry_id).first()).state, "Posted")

        await invoice.cancel()
        for entry_id in entry_ids:
            self.assertEqual((await JE.filter(id=entry_id).first()).state, "Cancelled")
