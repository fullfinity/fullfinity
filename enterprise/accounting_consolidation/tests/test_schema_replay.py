# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Fixture for this module's `complex` ledger hook (schema_changes.yaml): a group member's
Intercompany Contact is carried onto its company before the member's column is dropped.

Run with:
    ./fullfinity-server -c config.yaml test --module accounting_consolidation -k schema_replay
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.db import quote_identifier
from fullfinity.engine.testing import TestCase

# ABSOLUTE: the runner loads a test file with no parent package.
from fullfinity.enterprise.accounting_consolidation.migrations import carry_entity_contact_to_company


class CarryEntityContactToCompanyTest(TestCase):

    def _table(self):
        return quote_identifier(self.env.model_registry["ConsolidationEntity"]["_table_name"])

    async def _scenario(self):
        Company = get_model("Company")
        Contact = get_model("Contact")
        currency = (await Company.filter().order_by("id ASC").first()).currency_id
        first = (await Company.create(name="Replay Parent", currency=currency))[0]
        second = (await Company.create(name="Replay Subsidiary", currency=currency))[0]
        stands_for_first = (await Contact.create(name="Replay Parent (IC)", company=None))[0]
        stands_for_second = (await Contact.create(name="Replay Subsidiary (IC)", company=None))[0]
        group = (await get_model("ConsolidationGroup").create(name="Replay Group", currency=currency))[0]
        Entity = get_model("ConsolidationEntity")
        rows = await Entity.create([
            {"group": group.id, "company": first.id, "sequence": 10},
            {"group": group.id, "company": second.id, "sequence": 20},
        ])
        return first, second, stands_for_first, stands_for_second, rows

    async def test_member_contact_moves_to_its_company(self):
        first, second, c1, c2, rows = await self._scenario()
        await self.execute_ddl(
            f"ALTER TABLE {self._table()} ADD COLUMN IF NOT EXISTS contact_id integer"
        )
        try:
            await get_model("ConsolidationEntity").flush()
            await self.env.conn.execute(
                f"UPDATE {self._table()} SET contact_id = $1 WHERE id = $2", c1.id, rows[0].id
            )
            await self.env.conn.execute(
                f"UPDATE {self._table()} SET contact_id = $1 WHERE id = $2", c2.id, rows[1].id
            )

            await carry_entity_contact_to_company(self.env)

            Company = get_model("Company")
            self.assertEqual((await Company.filter(id=first.id).bypass_cache().first()).intercompany_contact_id, c1.id)
            self.assertEqual((await Company.filter(id=second.id).bypass_cache().first()).intercompany_contact_id, c2.id)
        finally:
            await self.execute_ddl(f"ALTER TABLE {self._table()} DROP COLUMN IF EXISTS contact_id")

    async def test_a_company_keeps_the_contact_it_has(self):
        first, _second, c1, c2, rows = await self._scenario()
        await get_model("Company").update([first], intercompany_contact=c2.id)
        await self.execute_ddl(
            f"ALTER TABLE {self._table()} ADD COLUMN IF NOT EXISTS contact_id integer"
        )
        try:
            await get_model("Company").flush()
            await self.env.conn.execute(
                f"UPDATE {self._table()} SET contact_id = $1 WHERE id = $2", c1.id, rows[0].id
            )

            await carry_entity_contact_to_company(self.env)

            kept = await get_model("Company").filter(id=first.id).bypass_cache().first()
            self.assertEqual(kept.intercompany_contact_id, c2.id)
        finally:
            await self.execute_ddl(f"ALTER TABLE {self._table()} DROP COLUMN IF EXISTS contact_id")

    async def test_no_op_without_the_old_column(self):
        await carry_entity_contact_to_company(self.env)
