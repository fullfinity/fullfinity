# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The tax lock date closes the tax basis history too: a change effective in a filed period
would rewrite that return, so it cannot be added, moved there, edited or removed.

Run with:
    ./fullfinity-server -c config.yaml test --module accounting -k tax_basis_lock
"""

import uuid
from datetime import date

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase


class TaxBasisLockTest(TestCase):
    async def setUp(self):
        await super().setUp()
        usd = await get_model("Currency").filter(name="USD").first()
        self.company = (await get_model("Company").create(name=f"Lock Co {uuid.uuid4().hex[:6]}", currency=usd.id))[0]
        await get_model("CompanyConfig").set_value("tax_lock_date", date(2026, 3, 31), self.company.id)
        self.Change = get_model("TaxBasisChange")

    async def test_a_change_in_a_filed_period_is_refused(self):
        with self.assertRaises(UserError):
            await self.Change.create(company=self.company.id, basis="Cash Basis", effective_from=date(2026, 3, 1))
        with self.assertRaises(UserError):
            await self.Change.create(company=self.company.id, basis="Cash Basis", effective_from="2026-03-31")

    async def test_an_open_change_cannot_be_moved_into_a_filed_period(self):
        change = (await self.Change.create(
            company=self.company.id, basis="Cash Basis", effective_from=date(2026, 4, 1),
        ))[0]
        with self.assertRaises(UserError):
            await change.update(effective_from=date(2026, 1, 1))
        await change.update(effective_from=date(2026, 7, 1))          # still open: allowed
        await change.delete()

    async def test_a_change_in_a_filed_period_cannot_be_edited_or_removed(self):
        await get_model("CompanyConfig").set_value("tax_lock_date", None, self.company.id)
        change = (await self.Change.create(
            company=self.company.id, basis="Cash Basis", effective_from=date(2026, 1, 1),
        ))[0]
        await get_model("CompanyConfig").set_value("tax_lock_date", date(2026, 3, 31), self.company.id)
        with self.assertRaises(UserError):
            await change.update(basis="Invoice Basis")
        with self.assertRaises(UserError):
            await change.delete()
