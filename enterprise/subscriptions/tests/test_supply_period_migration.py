# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""`data` fixture: a subscription invoice's billing period becomes its supply period.

Rebuilds the pre-upgrade shape — the old `subscription_period_*` columns beside the supply
period invoicing now owns — and runs the hook on it.

Run with:
    ./fullfinity-server -c config.yaml test --module subscriptions -k test_supply_period_migration
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.enterprise.subscriptions.migrations import billing_period_to_supply_period
from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class TestSupplyPeriodMigration(SubscriptionTestBase):
    async def test_billing_period_is_carried_and_a_stated_one_kept(self):
        FinancialDocument = get_model("FinancialDocument")
        table = FinancialDocument._table_name
        conn = self.env.conn
        sub = await self._make_sub()
        await sub.action_confirm()
        inv = await FinancialDocument.filter(subscription=sub.id).first()
        self.assertIsNotNone(inv)

        await self.execute_ddl(f'ALTER TABLE "{table}" ADD COLUMN IF NOT EXISTS "subscription_period_start" date')
        await self.execute_ddl(f'ALTER TABLE "{table}" ADD COLUMN IF NOT EXISTS "subscription_period_end" date')
        try:
            await conn.execute(
                f'UPDATE "{table}" SET subscription_period_start = $1, subscription_period_end = $2, '
                f"supply_date = NULL, supply_end_date = NULL WHERE id = $3",
                date(2026, 1, 1), date(2026, 1, 31), inv.id,
            )

            await billing_period_to_supply_period(self.env)

            row = await conn.fetchrow(f'SELECT supply_date, supply_end_date FROM "{table}" WHERE id = $1', inv.id)
            self.assertEqual(row["supply_date"], date(2026, 1, 1))
            self.assertEqual(row["supply_end_date"], date(2026, 1, 31))

            # A second run does not move a supply period that is already stated.
            await conn.execute(
                f'UPDATE "{table}" SET subscription_period_start = $1 WHERE id = $2', date(2025, 6, 1), inv.id
            )
            await billing_period_to_supply_period(self.env)
            row = await conn.fetchrow(f'SELECT supply_date FROM "{table}" WHERE id = $1', inv.id)
            self.assertEqual(row["supply_date"], date(2026, 1, 1))
        finally:
            await self.execute_ddl(f'ALTER TABLE "{table}" DROP COLUMN IF EXISTS "subscription_period_start"')
            await self.execute_ddl(f'ALTER TABLE "{table}" DROP COLUMN IF EXISTS "subscription_period_end"')

        await billing_period_to_supply_period(self.env)

    async def test_generated_invoice_states_its_billing_period(self):
        sub = await self._make_sub()
        await sub.action_confirm()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        inv = await get_model("FinancialDocument").filter(subscription=sub.id).first()
        self.assertEqual(inv.supply_date, sub.current_period_start)
        self.assertEqual(inv.supply_end_date, sub.current_period_end)
