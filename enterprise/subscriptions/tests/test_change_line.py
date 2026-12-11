# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Change Line: one recurring line changes its product (tier) and/or quantity from today, and
the difference for the rest of the period is billed or credited line by line. The preview takes
the same steps, so it shows what is billed.

Run with:
    ./fullfinity-server -c config.yaml test --module subscriptions -k test_change_line
"""

import uuid

from fullfinity.engine.base import MissingError, UserError, get_model
from fullfinity.enterprise.subscriptions.tests.test_itemised_proration import ItemisedProrationBase


class TestChangeLine(ItemisedProrationBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        u = uuid.uuid4().hex[:6]
        # A bigger tier of the same thing, taxed and booked alike.
        pro = await get_model("Product").create(
            name="CloudDesk Enterprise", default_code=f"SUBX-{u}", category=cls.category.id,
            sale_price=75.0, sale_allowed=True, is_subscription=True)
        await pro.update(sale_taxes=[["set", [cls.tax.id]]])
        cls.enterprise = await get_model("ProductVariant").filter(product=pro.id).first()

    async def _sub(self, sub):
        return await get_model("Subscription").filter(id=sub.id).prefetch_related("lines").first()

    async def test_a_new_tier_is_billed_as_the_difference_on_one_line(self):
        sub = await self._active(qty=1, price=30.0)
        line = await self._line(sub, self.variant)

        preview = await sub.preview_line_change(line, product=self.enterprise.id)
        outcome = await sub.change_line(line, product=self.enterprise.id)

        self.assertFalse(outcome["pending"])
        [inv] = await self._proration(sub, "Customer Invoice")
        [doc_line] = inv.lines
        self.assertEqual(doc_line.product_id, self.enterprise.id)
        self.assertAlmostEqual(doc_line.quantity * doc_line.unit_price, 30.0)   # (75 - 30) × 2/3
        self.assertAlmostEqual(inv.total_amount, 33.0)
        # The preview showed what was billed.
        self.assertFalse(preview["is_credit"])
        self.assertAlmostEqual(preview["amount_now"], inv.total_amount)
        self.assertAlmostEqual(preview["new_recurring_amount"], 75.0)
        sub = await self._sub(sub)
        changed = await self._line(sub, self.enterprise)
        self.assertEqual(changed.id, line.id)            # the same line, now the new tier
        self.assertAlmostEqual(changed.unit_price, 75.0)

    async def test_fewer_units_are_credited_and_the_preview_says_so(self):
        sub = await self._active(qty=3, price=30.0)
        line = await self._line(sub, self.variant)

        preview = await sub.preview_line_change(line, quantity=2)
        outcome = await sub.change_line(line, quantity=2)

        self.assertIsNone(outcome["invoice"])
        note = await get_model("FinancialDocument").filter(id=outcome["credit_note"].id).first()
        self.assertAlmostEqual(note.total_amount, 22.0)    # one unit, 20 for the days left, + tax
        self.assertTrue(preview["is_credit"])
        self.assertAlmostEqual(preview["amount_now"], 22.0)

    async def test_a_quantity_change_is_change_line(self):
        sub = await self._active(qty=2, price=30.0)
        await (await self._line(sub, self.variant)).update(per_unit=True)
        outcome = await sub.action_change_quantity(3)
        [inv] = await self._proration(sub, "Customer Invoice")
        self.assertEqual(outcome["invoice"].id, inv.id)

    async def test_on_a_trial_nothing_is_billed_and_the_new_line_governs_the_next_invoice(self):
        Subscription = get_model("Subscription")
        sub = await self._make_sub(plan=self.annual, qty=1, price=30.0, auto_post=True)
        await (await Subscription.filter(id=sub.id).first()).action_confirm()
        sub = await self._sub(sub)
        self.assertEqual(sub.state, "Trial")

        await sub.change_line(await self._line(sub, self.variant), product=self.enterprise.id)

        self.assertEqual(await get_model("FinancialDocument").filter(subscription=sub.id).count(), 0)
        sub = await self._sub(sub)
        self.assertAlmostEqual(sub.billed_recurring_net, 75.0)

    async def test_what_cannot_change_is_refused(self):
        sub = await self._active()
        line = await self._line(sub, self.variant)
        with self.assertRaises(UserError):
            await sub.change_line(line, quantity=0)
        one_time = (await get_model("SubscriptionLine").create(
            subscription=sub.id, description="Setup", charge_type="One-Time",
            quantity=1, unit_price=10.0))[0]
        with self.assertRaises(MissingError):
            await sub.change_line(one_time, quantity=2)
        unsellable = await get_model("Product").create(
            name="Not for sale", default_code=f"NFS-{uuid.uuid4().hex[:6]}", sale_allowed=False)
        variant = await get_model("ProductVariant").filter(product=unsellable.id).first()
        with self.assertRaises(UserError):
            await sub.change_line(line, product=variant.id)

    async def test_nothing_changed_bills_nothing(self):
        sub = await self._active()
        line = await self._line(sub, self.variant)
        outcome = await sub.change_line(line, product=self.variant.id, quantity=line.quantity)
        self.assertEqual(outcome, {"invoice": None, "credit_note": None, "charge": None,
                                   "pending": False})

    async def test_the_wizard_previews_and_changes(self):
        sub = await self._active(qty=1, price=30.0)
        line = await self._line(sub, self.variant)
        action = await line.action_change()
        self.assertEqual(action["model"], "SubscriptionChangeLineWizard")

        Wizard = get_model("SubscriptionChangeLineWizard")
        wizard = await Wizard.new({}, ctx=action["ctx"])
        self.assertEqual(wizard.line.id, line.id)
        wizard.product = self.enterprise
        await wizard.on_change_preview()
        self.assertAlmostEqual(wizard.amount_now, 33.0)
        self.assertAlmostEqual(wizard.new_recurring_amount, 75.0)

        result = await wizard.action_confirm()
        self.assertEqual(result["type"], "notify")
        self.assertEqual(len(await self._proration(sub, "Customer Invoice")), 1)

    async def test_the_wizard_asks_the_quantity_in_the_chosen_products_unit(self):
        sub = await self._active(qty=1, price=30.0)
        line = await self._line(sub, self.variant)
        packs = await get_model("UoM").create(name=f"Packs {uuid.uuid4().hex[:4]}", rounding=1.0)
        packed = await get_model("Product").create(
            name="Pack", default_code=f"PCK-{uuid.uuid4().hex[:6]}", category=self.category.id,
            sale_price=5.0, sale_allowed=True, is_subscription=True, uom=packs.id)
        pack = await get_model("ProductVariant").filter(product=packed.id).first()

        wizard = await get_model("SubscriptionChangeLineWizard").new(
            {}, ctx=(await line.action_change())["ctx"])
        self.assertEqual(wizard.uom.id, line.uom_id, "the line's own product: its own unit")

        wizard.product = pack
        wizard, changed = await wizard.trigger_ui_effects("product")
        self.assertIn("uom", changed)
        self.assertEqual(wizard.uom.id, packs.id, "asked in the unit the line will have")
