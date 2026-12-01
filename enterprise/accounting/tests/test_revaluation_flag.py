# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A currency revaluation's entries are flagged unrealised — when posted, and (`data` id=3,
`flag_revaluation_entries`) for revaluations posted before the flag existed — so return boxes
read from the books (Singapore's F5 Box 3: realised exchange differences) leave them out.

Run with:
    ./fullfinity-server -c config.yaml test --module accounting -k test_revaluation_flag
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.enterprise.accounting.migrations import flag_revaluation_entries
from fullfinity.enterprise.accounting.tests import test_revaluation


class RevaluationFlagTest(test_revaluation.TestCurrencyRevaluation):
    async def _revalued(self):
        CurrencyRevaluation = get_model("CurrencyRevaluation")
        reval = await CurrencyRevaluation.create(date=date(2026, 6, 30), company=self.company, journal=self.journal)
        await reval.action_revalue()
        return await CurrencyRevaluation.filter(id=reval.id).first()

    async def _flags(self, reval):
        JournalEntry = get_model("JournalEntry")
        return [
            (await JournalEntry.filter(id=entry_id).first()).unrealized_revaluation
            for entry_id in (reval.revaluation_entry_id, reval.reversal_entry_id)
        ]

    async def test_a_revaluation_and_its_reversal_are_unrealised(self):
        self.assertEqual(await self._flags(await self._revalued()), [True, True])

    async def test_revaluations_posted_before_the_flag_are_marked(self):
        reval = await self._revalued()
        # As a database from before the flag holds them: posted, unflagged (a posted entry is
        # locked to the ORM, so written the way the old schema left it).
        env = env_ctx.get()
        await env.conn.execute(
            "UPDATE journalentry SET unrealized_revaluation = false WHERE id = ANY($1::int[])",
            [reval.revaluation_entry_id, reval.reversal_entry_id],
        )
        await flag_revaluation_entries(env)
        self.assertEqual(await self._flags(reval), [True, True])
        await flag_revaluation_entries(env_ctx.get())  # idempotent
        self.assertEqual(await self._flags(reval), [True, True])

    # The inherited revaluation cases need not run again.
    test_revaluation_posts_unrealized_gain_and_reversal = None
    test_back_dated_revaluation_ignores_later_entries_and_names_the_contact = None
    test_cannot_revalue_twice = None
    test_revaluation_entries_are_refused_from_the_entry = None
    test_bank_in_company_currency_is_not_revalued = None
