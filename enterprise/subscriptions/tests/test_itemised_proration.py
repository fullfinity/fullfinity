# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A mid-period change is billed line by line: each changed subscription line becomes a
document line selling its own product, with its taxes and income account, for the part of
the period it changes. Increases are invoiced, decreases credited, and the credit is used.

Also the `data` fixture for ledger entry 5 (`record_what_each_line_was_billed`).

Run with:
    ./fullfinity-server -c config.yaml test --module subscriptions -k test_itemised_proration
"""

import uuid
from datetime import timedelta

from fullfinity.engine.base import company_today, get_model
from fullfinity.enterprise.subscriptions.migrations import record_what_each_line_was_billed
from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class ItemisedProrationBase(SubscriptionTestBase):
    """A 10% tax on both products; a period of 30 days with 20 left, so a change is billed
    for two thirds of a period."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        u = uuid.uuid4().hex[:6]
        Tax = get_model("Tax")
        cls.tax = await Tax.create(name=f"Sales Tax {u}", rate=10.0, applies_on="Both")
        payable = await get_model("Account").create(
            name=f"Tax Payable {u}", code=f"2250-{u}", type="Current Liability")
        await get_model("TaxDistribution").create(
            tax=cls.tax.id, account=payable.id, refund_account=payable.id, percentage=100.0)
        await cls.product.update(sale_taxes=[["set", [cls.tax.id]]])

        cls.storage_income = await get_model("Account").create(
            name=f"Storage Income {u}", code=f"4010-{u}", type="Income")
        category = await get_model("ProductCategory").create(
            name=f"Storage {u}", income_account=cls.storage_income.id)
        storage = await get_model("Product").create(
            name="Extra Storage", default_code=f"STO-{u}", category=category.id,
            sale_price=1.5, sale_allowed=True, is_subscription=True)
        await storage.update(sale_taxes=[["set", [cls.tax.id]]])
        cls.storage = await get_model("ProductVariant").filter(product=storage.id).first()

        cls.arrears = await get_model("RecurringPlan").create(
            name="Monthly in arrears", code="ma", interval_count=1, interval_unit="Month",
            billing_timing="In Arrears", auto_post=True, auto_charge=False)

    async def _active(self, qty=2, price=30.0, storage_gb=0, plan=None, auto_charge=False,
                      token=None, end_storage_at_period_end=False):
        """An active subscription whose period started 10 days ago and ends in 20."""
        Subscription = get_model("Subscription")
        sub = await self._make_sub(plan=plan, qty=qty, price=price, auto_post=True,
                                   auto_charge=auto_charge, token=token)
        if storage_gb:
            await get_model("SubscriptionLine").create(
                subscription=sub.id, product=self.storage.id, description="Extra storage",
                charge_type="Recurring", quantity=storage_gb, unit_price=1.5,
                cancel_at_period_end=end_storage_at_period_end)
        await (await Subscription.filter(id=sub.id).first()).action_confirm()
        today = await company_today(self.company.id)
        sub = await Subscription.filter(id=sub.id).first()
        await sub.update(current_period_start=today - timedelta(days=10),
                         current_period_end=today + timedelta(days=20))
        return await Subscription.filter(id=sub.id).prefetch_related("lines").first()

    async def _line(self, sub, product):
        return next(line for line in sub.lines if line.product_id == product.id)

    async def _proration(self, sub, doc_type):
        return await get_model("FinancialDocument").filter(
            subscription=sub.id, type=doc_type, reference=f"{sub.code} proration",
        ).prefetch_related("lines", "lines__taxes").all()

    async def _apply(self, sub):
        return await (await get_model("Subscription").filter(id=sub.id).first()).apply_changes()

    async def _period_invoice(self, sub):
        return await get_model("FinancialDocument").filter(
            subscription=sub.id, type="Customer Invoice", reference=sub.code,
        ).prefetch_related("lines").order_by("id DESC").first()

    async def _credit_lines(self, outcome):
        note = await get_model("FinancialDocument").filter(id=outcome["credit_note"].id).prefetch_related(
            "lines", "lines__reversed_line").first()
        return note, sorted(note.lines, key=lambda l: l.id)


class TestItemisedProration(ItemisedProrationBase):
    async def test_more_units_are_billed_as_those_units_with_their_product_and_tax(self):
        sub = await self._active(qty=2, price=30.0)
        await (await self._line(sub, self.variant)).update(quantity=3)

        outcome = await self._apply(sub)

        [inv] = await self._proration(sub, "Customer Invoice")
        self.assertEqual(outcome["invoice"].id, inv.id)
        self.assertIsNone(outcome["credit_note"])
        self.assertEqual(outcome["charge"], "Not Charged")   # auto-charge is off
        self.assertEqual(inv.state, "Posted")
        [line] = inv.lines
        self.assertEqual(line.product_id, self.variant.id)
        self.assertEqual(line.quantity, 1)
        self.assertAlmostEqual(line.unit_price, 20.0)        # 30 for 20 of 30 days
        self.assertEqual(line.account_id, self.income.id)
        self.assertEqual([tx.id for tx in line.taxes], [self.tax.id])
        self.assertAlmostEqual(inv.total_amount, 22.0)       # taxed, as the period invoice is
        self.assertIn("2 Units → 3 Units", line.description)
        self.assertIn("20 of 30 days", line.description)
        self.assertEqual(inv.tax_rule_id, sub.tax_rule_id)

    async def test_a_line_added_is_billed_as_its_own_product_and_account(self):
        sub = await self._active()
        await get_model("SubscriptionLine").create(
            subscription=sub.id, product=self.storage.id, description="Extra storage",
            charge_type="Recurring", quantity=10, unit_price=1.5)

        await self._apply(sub)

        [inv] = await self._proration(sub, "Customer Invoice")
        [line] = inv.lines
        self.assertEqual(line.product_id, self.storage.id)
        self.assertEqual(line.account_id, self.storage_income.id)
        self.assertEqual(line.quantity, 10)
        self.assertAlmostEqual(line.unit_price, 1.0)         # 1.5 for two thirds of a period

    async def test_a_line_removed_is_still_credited_for_the_days_left(self):
        """The line is gone when the change is settled; what it was billed is not."""
        sub = await self._active(storage_gb=10)
        await (await self._line(sub, self.storage)).delete()

        outcome = await self._apply(sub)

        self.assertIsNone(outcome["invoice"])
        [note] = await self._proration(sub, "Credit Note")
        [line] = note.lines
        self.assertEqual(line.product_id, self.storage.id)
        self.assertEqual(line.account_id, self.storage_income.id)
        self.assertEqual([tx.id for tx in line.taxes], [self.tax.id])
        self.assertEqual(line.quantity, 10)
        self.assertAlmostEqual(note.total_amount, 11.0)      # 10 × 1.00, plus 10% tax given back
        self.assertTrue(note.source_document)
        self.assertTrue(note.credit_reason)

    async def test_an_increase_and_a_decrease_are_netted_by_applying_the_credit(self):
        sub = await self._active(qty=2, price=30.0, storage_gb=10)
        await (await self._line(sub, self.variant)).update(quantity=3)
        await (await self._line(sub, self.storage)).delete()

        outcome = await self._apply(sub)

        inv = await get_model("FinancialDocument").filter(id=outcome["invoice"].id).first()
        note = await get_model("FinancialDocument").filter(id=outcome["credit_note"].id).first()
        self.assertAlmostEqual(inv.total_amount, 22.0)
        self.assertAlmostEqual(note.total_amount, 11.0)
        # The credit names the storage line the period invoice billed (still unpaid: auto-charge
        # is off), but is used on what the change bills, as its preview said — not on that
        # invoice.
        period = await self._period_invoice(sub)
        self.assertAlmostEqual(period.total_due, period.total_amount)
        self.assertAlmostEqual(inv.total_due, 11.0)          # the credit was used
        self.assertEqual(note.payment_status, "Paid")

    async def test_a_new_price_is_billed_as_the_difference(self):
        sub = await self._active(qty=2, price=30.0)
        await (await self._line(sub, self.variant)).update(unit_price=45.0)

        await self._apply(sub)

        [inv] = await self._proration(sub, "Customer Invoice")
        [line] = inv.lines
        self.assertEqual(line.quantity, 2)
        self.assertAlmostEqual(line.quantity * line.unit_price, 20.0)   # (90 - 60) × 2/3

    async def test_a_change_of_taxes_alone_bills_nothing(self):
        sub = await self._active()
        await (await self._line(sub, self.variant)).update(taxes=[["clear"]])

        outcome = await self._apply(sub)

        self.assertIsNone(outcome["invoice"])
        self.assertIsNone(outcome["credit_note"])

    async def test_a_line_ending_at_period_end_that_was_not_billed_is_not_charged(self):
        """It was left off this period's invoice, so it is not part of what changed."""
        sub = await self._active(qty=2, storage_gb=10, end_storage_at_period_end=True)
        await (await self._line(sub, self.variant)).update(quantity=3)

        await self._apply(sub)

        [inv] = await self._proration(sub, "Customer Invoice")
        self.assertEqual([line.product_id for line in inv.lines], [self.variant.id])
        self.assertEqual(await self._proration(sub, "Credit Note"), [])

    async def test_in_arrears_an_upgrade_credits_the_days_already_used(self):
        """The period invoice, raised at its end, bills the whole period at the new quantity."""
        sub = await self._active(plan=self.arrears, qty=2, price=30.0)
        self.assertEqual(await get_model("FinancialDocument").filter(subscription=sub.id).count(), 0)
        await (await self._line(sub, self.variant)).update(quantity=3)

        outcome = await self._apply(sub)

        self.assertIsNone(outcome["invoice"])
        [note] = await self._proration(sub, "Credit Note")
        [line] = note.lines
        self.assertEqual(line.quantity, 1)
        self.assertAlmostEqual(line.unit_price, 10.0)        # 30 for the 10 of 30 days used

    async def test_a_declined_proration_charge_starts_dunning(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Failing Gateway", integration_category="Online Payment",
            provides=await Integration.provides_commands("payments"), enabled=True)
        token = await get_model("PaymentToken").create(
            token_reference=f"tok_{uuid.uuid4().hex[:8]}", integration=integration.id,
            contact=self.customer.id, company=self.company.id,
            payment_method_type="card", state="Active", verification_status="Verified")
        sub = await self._active(qty=2, auto_charge=True, token=token)
        sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("lines").first()
        await sub.update(billing_status="Current", dunning_attempts=0)
        await (await self._line(sub, self.variant)).update(quantity=3)

        outcome = await self._apply(sub)

        self.assertEqual(outcome["charge"], "Declined")
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.billing_status, "Past Due")


class TestCreditIsUsedNotOwed(ItemisedProrationBase):
    async def test_a_proration_credit_is_never_the_invoice_owed(self):
        sub = await self._active(storage_gb=10)
        await (await self._line(sub, self.storage)).delete()
        await self._apply(sub)

        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual({inv.type for inv in await sub._unpaid_invoices()}, {"Customer Invoice"})

    async def test_the_next_invoice_uses_the_credit(self):
        sub = await self._active(qty=2, price=30.0, storage_gb=10)
        await (await self._line(sub, self.storage)).delete()
        await self._apply(sub)

        inv = await (await get_model("Subscription").filter(id=sub.id).first()).generate_invoice()

        inv = await get_model("FinancialDocument").filter(id=inv.id).first()
        self.assertAlmostEqual(inv.total_amount, 66.0)       # 2 × 30, plus tax
        self.assertAlmostEqual(inv.total_due, 55.0)          # less the 11 credited


class TestACreditNamesWhatBilledIt(ItemisedProrationBase):
    """A proration credit gives back from the invoice lines that billed the line this period,
    newest first, never more than each has left — so it corrects, and is reversed at Stripe
    against, the sale that charged it (#416). Before, it named the subscription's newest
    invoice, whatever that billed."""

    async def test_a_credit_reverses_the_invoice_that_billed_it_not_the_newest(self):
        sub = await self._active(qty=2, price=30.0)
        await (await self._line(sub, self.variant)).update(quantity=3)      # billed by A
        upgrade = (await self._apply(sub))["invoice"]
        sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("lines").first()
        await get_model("SubscriptionLine").create(                        # billed by B
            subscription=sub.id, product=self.storage.id, description="Extra storage",
            charge_type="Recurring", quantity=10, unit_price=1.5)
        storage = (await self._apply(sub))["invoice"]
        sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("lines").first()
        await (await self._line(sub, self.variant)).update(quantity=2)

        note, [line] = await self._credit_lines(await self._apply(sub))

        upgrade = await get_model("FinancialDocument").filter(id=upgrade.id).prefetch_related("lines").first()
        self.assertEqual(line.reversed_line_id, upgrade.lines[0].id)
        self.assertEqual(note.source_document, upgrade.number)
        self.assertNotIn(storage.number, note.source_document)
        self.assertAlmostEqual(line.subtotal, 20.0)

    async def test_a_credit_beyond_the_newest_invoice_is_split_exactly_across_those_that_billed_it(self):
        sub = await self._active(qty=2, price=30.0)
        period = await self._period_invoice(sub)
        await (await self._line(sub, self.variant)).update(quantity=3)
        upgrade = (await self._apply(sub))["invoice"]
        sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("lines").first()
        await (await self._line(sub, self.variant)).update(quantity=1)      # 40 to give back

        note, lines = await self._credit_lines(await self._apply(sub))

        upgrade = await get_model("FinancialDocument").filter(id=upgrade.id).prefetch_related("lines").first()
        self.assertEqual([l.reversed_line_id for l in lines], [upgrade.lines[0].id, period.lines[0].id])
        self.assertEqual([round(l.subtotal, 2) for l in lines], [20.0, 20.0])
        self.assertEqual(note.source_document, f"{upgrade.number}, {period.number}")
        self.assertAlmostEqual(note.total_amount, 44.0)                    # 40, plus 10% tax

    async def test_what_a_line_gave_back_is_not_given_back_again(self):
        sub = await self._active(qty=2, price=30.0)
        period = await self._period_invoice(sub)
        await (await self._line(sub, self.variant)).update(quantity=3)
        upgrade = (await self._apply(sub))["invoice"]
        for quantity in (2, 1):
            sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("lines").first()
            await (await self._line(sub, self.variant)).update(quantity=quantity)
            _note, [line] = await self._credit_lines(await self._apply(sub))
            upgrade = await get_model("FinancialDocument").filter(id=upgrade.id).prefetch_related("lines").first()
            # The first 20 comes back from the upgrade; that spent, the next from the period invoice.
            expected = upgrade.lines[0].id if quantity == 2 else period.lines[0].id
            self.assertEqual(line.reversed_line_id, expected)
            self.assertAlmostEqual(line.subtotal, 20.0)

    async def test_a_credit_for_a_line_whose_invoices_were_not_recorded_still_names_one(self):
        """A baseline written before invoices were recorded on it (until the next period
        invoice): the credit reverses no line and names the subscription's newest invoice."""
        sub = await self._active(storage_gb=10)
        for row in await get_model("SubscriptionBilledLine").filter(subscription=sub.id).all():
            await row.update(billed_by=[["clear"]])
        newest = await self._period_invoice(sub)
        await (await self._line(sub, self.storage)).delete()

        note, [line] = await self._credit_lines(await self._apply(sub))

        self.assertIsNone(line.reversed_line_id)
        self.assertEqual(note.source_document, newest.number)

    async def test_the_period_invoice_records_what_it_billed_and_a_change_carries_it(self):
        sub = await self._active(qty=2, price=30.0, storage_gb=10)
        period = await self._period_invoice(sub)
        Billed = get_model("SubscriptionBilledLine")
        rows = await Billed.filter(subscription=sub.id).prefetch_related("billed_by").all()
        self.assertEqual(sorted(l.id for row in rows for l in row.billed_by),
                         sorted(l.id for l in period.lines))
        await (await self._line(sub, self.variant)).update(quantity=3)
        upgrade = (await self._apply(sub))["invoice"]
        upgrade = await get_model("FinancialDocument").filter(id=upgrade.id).prefetch_related("lines").first()
        variant_line = await self._line(sub, self.variant)
        row = await Billed.filter(subscription=sub.id, line=variant_line.id).prefetch_related("billed_by").first()
        period_variant = next(l for l in period.lines if l.product_id == self.variant.id)
        self.assertEqual(sorted(l.id for l in row.billed_by), sorted([period_variant.id, upgrade.lines[0].id]))


class TestRecordWhatEachLineWasBilled(ItemisedProrationBase):
    """`data` fixture: a subscription billed before lines were recorded one by one."""

    async def test_lines_are_recorded_and_unapplied_edits_kept_as_a_balance(self):
        Billed = get_model("SubscriptionBilledLine")
        sub = await self._active(qty=2, price=30.0)
        await Billed.filter(subscription=sub.id).delete()
        # Billed 70 for the period; the lines now come to 60 (an edit not yet applied).
        await get_model("Subscription").update([sub], billed_recurring_net=70.0)

        await record_what_each_line_was_billed(self.env)

        rows = await Billed.filter(subscription=sub.id).order_by("sequence ASC").all()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].line_id, (await self._line(sub, self.variant)).id)
        self.assertAlmostEqual(rows[0].subtotal, 60.0)
        self.assertIsNone(rows[1].line_id)
        self.assertAlmostEqual(rows[1].subtotal, 10.0)
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertAlmostEqual(sub.billed_recurring_net, 70.0)

        # Run again: a subscription that has its record is left alone.
        await record_what_each_line_was_billed(self.env)
        self.assertEqual(await Billed.filter(subscription=sub.id).count(), 2)

        # Applying settles the balance: the 10 not billed by any line is credited.
        outcome = await self._apply(sub)
        self.assertIsNotNone(outcome["credit_note"])
