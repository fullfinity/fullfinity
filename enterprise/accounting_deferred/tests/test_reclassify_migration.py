# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Fixture for accounting_deferred ledger entry 1 — `reclassify_document_deferrals`.

A deferral confirmed from an invoice before the reclassification existed posted only its
recognitions: income was credited by the invoice AND by every slice, and the deferral account
was debited by slices nothing had credited. The upgrade rehearsal (tests/upgrade_rehearsal.py)
found the deferral proof failing on every such entry once the upgraded database traded on. The
migration posts the missing reclassification, so the books read as if it had always been there.

Run with:
    ./fullfinity-server -c config.yaml test --module accounting_deferred -k test_reclassify_migration
"""
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.enterprise.accounting_deferred.migrations import reclassify_document_deferrals
from fullfinity.enterprise.accounting_deferred.tests.test_deferred import DeferredDocumentBase


class TestReclassifyDocumentDeferrals(DeferredDocumentBase):
    async def _legacy(self, invoice, periods=4, recognise=2):
        """A deferral as the old release left it: confirmed and recognising, no reclass."""
        DeferredEntry = get_model("DeferredEntry")
        await invoice.action_defer()
        entry = await DeferredEntry.filter(source_document=invoice.id).first()
        await entry.update(method_number=periods, deferred_account=self.deferred_rev,
                           recognition_account=self.income, start_date=date(2024, 1, 1))
        await entry._build_board()
        await entry.update(state="Running")
        entry = await DeferredEntry.filter(id=entry.id).prefetch_related("lines").first()
        for line in sorted(entry.lines, key=lambda l: l.sequence)[:recognise]:
            await entry._post_line(line)
        return await DeferredEntry.filter(id=entry.id).first()

    async def test_the_missing_reclassification_is_posted(self):
        invoice = await self._posted(amount=1200.0)
        entry = await self._legacy(invoice, periods=4, recognise=2)
        self.assertIsNone(entry.reclass_entry_id)
        # What the old release booked: income 1,200 + 600 recognised; deferral -600.
        self.assertEqual(await self._balance(self.income), 1800.0)
        self.assertEqual(await self._balance(self.deferred_rev), -600.0)

        await reclassify_document_deferrals(self.env)

        entry = await get_model("DeferredEntry").filter(id=entry.id).prefetch_related("reclass_entry").first()
        self.assertIsNotNone(entry.reclass_entry_id)
        self.assertEqual(entry.reclass_entry.date, invoice.date)
        # Income carries what has been recognised; the deferral holds what has not.
        self.assertEqual(await self._balance(self.income), 600.0)
        self.assertEqual(await self._balance(self.deferred_rev), 600.0)

        # Idempotent: a second run posts nothing more.
        await reclassify_document_deferrals(self.env)
        self.assertEqual(await self._balance(self.income), 600.0)

    async def test_a_deferral_that_has_its_reclassification_is_left_alone(self):
        invoice = await self._posted(amount=1200.0)
        entry = await self._defer(invoice, periods=2)
        before = entry.reclass_entry_id
        await reclassify_document_deferrals(self.env)
        entry = await get_model("DeferredEntry").filter(id=entry.id).first()
        self.assertEqual(entry.reclass_entry_id, before)
        self.assertEqual(await self._balance(self.income), 1200.0)
