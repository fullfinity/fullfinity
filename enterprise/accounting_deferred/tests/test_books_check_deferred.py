# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Books check: a confirmed deferral's schedule spreads exactly its amount.

Run:
    ./fullfinity-server -c config.yaml test --module accounting_deferred -k test_books_check_deferred
"""

from fullfinity.engine.base import Model, get_model

from fullfinity.enterprise.accounting_deferred.tests.test_deferred import DeferredTestBase


class TestBooksCheckDeferred(DeferredTestBase):
    async def _findings(self, check):
        found = await get_model("BooksCheck").run(self.company.id)
        return found, [item for item in found if item["check"] == check]

    async def test_a_running_deferral_reconciles(self):
        entry = await self._deferred(total_amount=1000.0, method_number=3)
        await entry.action_confirm()
        await entry.action_recognize()
        found, _ = await self._findings("Deferral schedule")
        self.assertEqual(found, [])

    async def test_a_schedule_that_does_not_add_up_is_reported(self):
        entry = await self._deferred(total_amount=1200.0, method_number=12)
        await entry.action_confirm()
        line = await get_model("DeferredRecognitionLine").filter(deferred=entry.id).first()
        await line.update(amount=line.amount + 1.0)
        _found, schedule = await self._findings("Deferral schedule")
        self.assertEqual(len(schedule), 1, _found)
        self.assertEqual(schedule[0]["record_ids"], [entry.id])
        self.assertAlmostEqual(schedule[0]["first"], 1200.0, places=2)
        self.assertAlmostEqual(schedule[0]["second"], 1201.0, places=2)

    async def test_recognized_and_remaining_that_do_not_add_up_are_reported(self):
        DeferredEntry = get_model("DeferredEntry")
        entry = await self._deferred(total_amount=1200.0, method_number=12)
        await entry.action_confirm()
        # A stale stored figure, written behind the computation's back.
        await Model.flush("DeferredEntry")
        await self.env.conn.execute(
            f'UPDATE "{DeferredEntry._table_name}" SET deferred_balance = deferred_balance - 5 WHERE id = $1',
            entry.id,
        )
        _found, totals = await self._findings("Deferral recognized and remaining")
        self.assertEqual(len(totals), 1, _found)
        self.assertAlmostEqual(totals[0]["difference"], 5.0, places=2)
