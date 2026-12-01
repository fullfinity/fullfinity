# SPDX-License-Identifier: Apache-2.0
"""A tender that is not money received books against what it is at the shift close.

A Gift Card, Loyalty or Customer Account tender gets a BANK journal by default (it is the
only kind of journal a tender may name). The close used to debit that journal's account,
so redeeming a gift card at the till raised the bank balance by money that never arrived,
left the gift-card liability its sale had credited untouched, and an on-account tender
never reached the customer's receivable. The entry balanced, so nothing raised.

Points redeemed (booked as a sales discount) are pinned in pos_promotions
(`TestPosLoyalty`): points only exist with the promotions bridge, and spending them needs a
customer who holds them, so the case cannot be staged honestly from base POS.
"""
import uuid

from fullfinity.engine.base import get_model, UserError
from fullfinity.modules.pos.tests.test_pos_cash_sale import PosTestBase


class TestTenderCloseAccounts(PosTestBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        u = uuid.uuid4().hex[:6]
        cls.bank_account = await cls.Account.create(name=f"POS Bank {u}", code=f"1010-{u}", type="Bank and Cash")
        seq = await cls.Sequence.create(identifier=f"pos_bank_{u}", prefix=f"PB{u}-", size=5, next_number=1)
        cls.bank_journal = await cls.Journal.create(
            name=f"POS Bank {u}", type="Bank", default_account=cls.bank_account.id,
            company=cls.company.id, currency=cls.currency.id, numbering_sequence=seq.id,
        )

    async def _tender(self, kind):
        return await self.PosTenderType.create(
            name=f"{kind} {uuid.uuid4().hex[:6]}", kind=kind, journal=self.bank_journal.id,
            is_cash=False, company=self.company.id,
        )

    async def _close_with(self, tender, customer=None):
        """One 40.00 sale paid wholly with `tender`; returns the closing entry's lines."""
        product, variant = await self._make_product(40.0)
        await self._add_stock(variant, 5)
        register = await self._make_register()
        await register.update(tender_types=[["link", tender.id]])
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session, customer=customer)
        await sale.add_line(variant, qty=1, unit_price=40.0)
        await sale.add_tender(tender, 40.0)
        await sale.action_finalize()
        await session.action_close(counted_cash=0.0)
        await session.fetch_related("entry", "entry__lines")
        return [line for line in session.entry.lines if line.debit]

    async def test_gift_card_redemption_relieves_the_liability_not_the_bank(self):
        debits = await self._close_with(await self._tender("Gift Card"))
        accounts = {line.account_id for line in debits}
        self.assertIn(self.gc_account.id, accounts)       # the register's gift-card account
        self.assertNotIn(self.bank_account.id, accounts)

    async def test_account_tender_charges_the_customers_receivable(self):
        customer = await self.Contact.create(name=f"Account {uuid.uuid4().hex[:6]}", is_customer=True)
        debits = await self._close_with(await self._tender("Customer Account"), customer=customer)
        receivable = await self.Account.resolve_role(
            "accounts_receivable", company_id=self.company.id, required=True)
        self.assertEqual([(line.account_id, line.contact_id) for line in debits],
                         [(receivable.id, customer.id)])
        self.assertAlmostEqual(float(debits[0].debit), 40.0, places=2)

    async def test_money_tenders_still_book_through_their_journal(self):
        debits = await self._close_with(await self._tender("Card"))
        self.assertEqual({line.account_id for line in debits}, {self.bank_account.id})


class TestRegisterAccountDefaults(PosTestBase):
    async def test_optional_accounts_are_left_to_key_accounts(self):
        """Regression: a new register stamped the gift-card, tip and cash-difference accounts
        its roles resolved to at creation — before Key Accounts were mapped that was the first
        current liability (Tax Payable), kept for good. Only the required one is pre-filled."""
        defaults = await self.PosRegister._default_get({})
        self.assertTrue(defaults.get("sales_account"))
        for field in ("gift_card_account", "tip_account", "cash_difference_account"):
            self.assertFalse(defaults.get(field), field)
