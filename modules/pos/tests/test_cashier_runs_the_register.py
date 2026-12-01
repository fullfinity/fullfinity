# SPDX-License-Identifier: Apache-2.0
"""A Cashier — the role made for exactly this — runs a whole shift on the register.

The browser journey (tests/journeys) found that someone holding only the Cashier group could
not: opening the till read the register's pricelist and the on-hand counts, which the group
could not read, and closing the shift read the books (journals, accounts) the close posts to.
Every test before it ran the register as an administrator, who reads everything.

Driven through the register's own calls, under the Cashier's real access.
"""
import uuid

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase


class TestCashierRunsTheRegister(TestCase):
    async def setUp(self):
        by_ident = lambda model, ident: get_model(model).filter(identifier=ident).first()  # noqa: E731
        self.register = await by_ident("PosRegister", "demo_pos_register_kiosk")
        self.cash = await by_ident("PosTenderType", "demo_pos_tender_cash")
        mouse = await by_ident("Product", "demo_product_precision_mouse")
        if not (self.register and self.cash and mouse):
            self.skipTest("the POS demo data is not installed")
        variant = await get_model("ProductVariant").filter(product=mouse.id).first()
        self.line = {"variant_id": variant.id, "qty": 1}
        open_session = await get_model("RegisterSession").filter(
            register=self.register.id, state="Open").first()
        if open_session:
            self.skipTest("the demo kiosk already has an open session")
        self.cashier = await self.role_user("pos_cashier_group")

    async def test_a_cashier_opens_sells_and_closes(self):
        Session, Sale = get_model("RegisterSession"), get_model("PosSale")
        async with self.act_as_role("pos_cashier_group"):
            boot = await get_model("PosRegister").ui_bootstrap(self.register.id)
            self.assertTrue(boot, "the register would not open for a cashier")
            shift = await Session.open_for(self.register.id, opening_float=100.0, cashier_id=self.cashier.id)
            quoted = await Sale.quote(self.register.id, shift["id"], [self.line],
                                      sale_uuid=f"cashier-{uuid.uuid4().hex[:8]}")
            await Sale.checkout(self.register.id, shift["id"], [self.line],
                                [{"tender_type_id": self.cash.id, "amount": quoted["rounded_total"]}],
                                sale_uuid=f"cashier-{uuid.uuid4().hex[:8]}")
            expected = (await Session.x_report(shift["id"]))["expected_cash"]
            await Session.close_ui(shift["id"], counted_cash=expected)

        # The promotions bridge's tenders, where installed: a gift card or a customer's
        # points looked up at the till must answer ("not found" is an answer), not refuse.
        Register = get_model("PosRegister")
        if "lookup_gift_card" in dir(Register):
            customer = await get_model("Contact").filter(identifier="demo_customer_northwind_traders").first()
            async with self.act_as_role("pos_cashier_group"):
                with self.assertRaises(UserError):
                    await Register.lookup_gift_card("NO-SUCH-CARD")
                if customer:
                    balance = await Register.lookup_loyalty(self.register.id, customer.id)
                    self.assertIn("points", balance)

        session = await Session.filter(id=shift["id"]).get()
        self.assertEqual(session.state, "Closed")
        await session.fetch_related("entry")
        self.assertIsNotNone(session.entry, "the close posted no entry")
        self.assertEqual(session.entry.state, "Posted")
