# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A subscription line charges the product's taxes under the customer's rule.

A line raised without the form charges the product's taxes under its document's tax
rule (TaxRule.line_taxes), and a new customer moves every line onto their rule. The form's
product effect used to be the only place this happened.
"""

import uuid
from datetime import date, datetime, timedelta

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.testing import TestCase

class _RuleFixture(TestCase):
    """A standard 20% tax the product carries, and a rule that maps it to 0%."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        unique = uuid.uuid4().hex[:6]
        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        Tax = get_model("Tax")
        cls.standard = await Tax.create(name=f"Std {unique}", rate=20.0, applies_on="Both")
        cls.zero = await Tax.create(name=f"Zero {unique}", rate=0.0, applies_on="Both")
        account = await get_model("Account").create(
            name=f"Rule Tax {unique}", code=f"2240-{unique}", type="Current Liability"
        )
        for tax in (cls.standard, cls.zero):
            await get_model("TaxDistribution").create(
                tax=tax.id, account=account.id, refund_account=account.id, percentage=100.0
            )
        cls.rule = await get_model("TaxRule").create(name=f"Rule {unique}", company=cls.company.id)
        await get_model("TaxRuleTaxMapping").create(
            tax_rule=cls.rule.id, tax_src=cls.standard.id, tax_dest=cls.zero.id
        )
        Contact = get_model("Contact")
        cls.ruled = await Contact.create(
            name=f"Ruled {unique}", entity_type="Company", tax_rule=cls.rule.id,
            is_customer=True, is_vendor=True,
        )
        cls.plain = await Contact.create(
            name=f"Plain {unique}", entity_type="Company", is_customer=True, is_vendor=True,
        )
        product = await get_model("Product").create(
            name=f"Ruled Item {unique}", sale_price=100.0, cost_price=50.0,
            sale_allowed=True, purchase_allowed=True, track_inventory=False,
        )
        await product.update(
            sale_taxes=[["set", [cls.standard.id]]], purchase_taxes=[["set", [cls.standard.id]]]
        )
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def tax_ids(self, line_model, line):
        reread = await get_model(line_model).filter(id=line.id).prefetch_related("taxes").first()
        return sorted(tax.id for tax in reread.taxes or [])


class TestLinesFollowTheRule(_RuleFixture):
    async def _document(self, partner):
        plan = (await get_model("RecurringPlan").create(
            name=f"Rule Plan {uuid.uuid4().hex[:6]}", code=uuid.uuid4().hex[:8],
            interval_count=1, interval_unit="Month", billing_timing="In Advance",
            auto_post=False, auto_charge=False,
        ))[0]
        return (await get_model("Subscription").create(
            contact=partner.id, company=self.company.id, currency=self.company.currency.id,
            start_date=date.today(), recurring_plan=plan.id,
        ))[0]

    async def _line(self, document):
        return (await get_model("SubscriptionLine").create(subscription=document.id, product=self.variant.id, quantity=1.0, description="Item"))[0]

    async def test_a_line_raised_without_the_form_charges_the_rule(self):
        line = await self._line(await self._document(self.ruled))
        self.assertEqual(await self.tax_ids("SubscriptionLine", line), [self.zero.id])

    async def test_a_new_customer_retaxes_every_line(self):
        document = await self._document(self.plain)
        line = await self._line(document)
        self.assertEqual(await self.tax_ids("SubscriptionLine", line), [self.standard.id])
        await document.update(contact=self.ruled.id)
        self.assertEqual(await self.tax_ids("SubscriptionLine", line), [self.zero.id])
