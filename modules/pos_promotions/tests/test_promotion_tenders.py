# SPDX-License-Identifier: Apache-2.0
"""A register can take gift cards and loyalty points once the bridge is installed.

The bridge added Gift Card and Loyalty tender KINDS, but a register offers only the tenders
it lists, and nothing created one of either kind — so the flows existed and never appeared.
`provision_promotion_tenders` (run at install, and as ledger `data` id=5 on databases that
already had the bridge) gives each company with a register one of each and links them to its
registers; the register form says so when one is still missing. This file is that entry's
fixture.

Run: ./fullfinity-server -c config.yaml test --module pos_promotions -k test_promotion_tenders
"""

import uuid

from fullfinity.engine.base import get_model

from fullfinity.modules.pos.tests.test_pos_cash_sale import PosTestBase
from fullfinity.modules.pos_promotions.migrations import provision_promotion_tenders


class TestPromotionTenders(PosTestBase):

    async def _kinds(self, register):
        register = await self.PosRegister.filter(id=register.id).prefetch_related("tender_types").first()
        return sorted(tender.kind for tender in register.tender_types or [])

    async def test_a_register_without_them_gets_both_and_says_so_until_then(self):
        register = await self._make_register()
        await register.update(tender_types=[["set", [self.cash_tender.id]]])
        register = await self.PosRegister.filter(id=register.id).first()
        self.assertTrue(register.missing_promotion_tenders)

        await provision_promotion_tenders(self.env)

        self.assertEqual(await self._kinds(register), ["Cash", "Gift Card", "Loyalty"])
        register = await self.PosRegister.filter(id=register.id).first()
        self.assertFalse(register.missing_promotion_tenders)

    async def test_running_again_creates_and_links_nothing_more(self):
        register = await self._make_register()
        await register.update(tender_types=[["set", [self.cash_tender.id]]])
        await provision_promotion_tenders(self.env)
        count = await get_model("PosTenderType").filter(
            company=self.company.id, kind__in=["Gift Card", "Loyalty"], active__in=[True, False]
        ).count()
        await provision_promotion_tenders(self.env)
        self.assertEqual(await get_model("PosTenderType").filter(
            company=self.company.id, kind__in=["Gift Card", "Loyalty"], active__in=[True, False]
        ).count(), count)
        self.assertEqual(await self._kinds(register), ["Cash", "Gift Card", "Loyalty"])

    async def test_a_company_with_no_tender_of_the_kind_gets_one_with_a_journal(self):
        u = uuid.uuid4().hex[:6]
        company = await get_model("Company").create(name=f"Tender Co {u}", currency=self.currency.id)
        warehouse = await self.Warehouse.create(name=f"WH T {u}", code=f"T{u[:4]}", company=company.id)
        register, _cash = await self._company_register(company, warehouse)
        await provision_promotion_tenders(self.env)
        tenders = await get_model("PosTenderType").filter(
            company=company.id, kind__in=["Gift Card", "Loyalty"]
        ).all()
        self.assertEqual(sorted(tender.kind for tender in tenders), ["Gift Card", "Loyalty"])
        self.assertTrue(all(tender.journal_id for tender in tenders))
        self.assertEqual(await self._kinds(register), ["Cash", "Gift Card", "Loyalty"])
