# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Subscription engine tests.

Covered: lifecycle (trial / no-trial / pause / resume / churn / close) with MRR
movement logging, invoice generation (lines, account resolution, posting, the
subscription↔invoice link), MRR normalization across cadences, proration on
mid-cycle change, and the dunning path (failed auto-charge → Past Due → churn).

Run:
    ./fullfinity-server -c config.yaml -db <db> test --module subscriptions
"""

import uuid
from dateutil.relativedelta import relativedelta
from datetime import date, datetime, timedelta, timezone

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import AccessError, company_today, get_model, UserError


class SubscriptionTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        RecurringPlan = get_model("RecurringPlan")

        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)

        cls.company = await Company.create(name="Sub Test Co", currency=cls.usd.id)

        u = uuid.uuid4().hex[:6]
        cls.receivable = await Account.create(
            name="AR Sub", code=f"1200-S-{u}", type="Receivable", reconcile=True
        )
        cls.income = await Account.create(name="Income Sub", code=f"4000-S-{u}", type="Income")

        cls.inv_seq = await Sequence.create(
            identifier=f"sub_test_inv_{u}", prefix="INV-S-", size=4, next_number=1
        )
        cls.sale_journal = await Journal.create(
            name="Sales Sub", type="Sale", default_account=cls.receivable.id,
            company=cls.company.id, currency=cls.usd.id, numbering_sequence=cls.inv_seq.id,
        )

        cls.customer = await Contact.create(
            name="Sub Customer", entity_type="Company", is_customer=True, company=cls.company.id
        )

        cls.category = await ProductCategory.create(
            name=f"SaaS {u}", income_account=cls.income.id
        )
        cls.product = await Product.create(
            name="CloudDesk Pro", default_code=f"SUB-{u}", category=cls.category.id,
            sale_price=100.0, sale_allowed=True, is_subscription=True,
        )
        cls.variant = await ProductVariant.filter(product=cls.product.id).first()
        if not cls.variant:
            cls.variant = await ProductVariant.create(product=cls.product.id)

        cls.monthly = await RecurringPlan.create(
            name="Monthly", code="m", interval_count=1, interval_unit="Month",
            billing_timing="In Advance", auto_post=False, auto_charge=False,
        )
        cls.annual = await RecurringPlan.create(
            name="Annual", code="a", interval_count=1, interval_unit="Year",
            billing_timing="In Advance", trial_days=14, auto_post=False, auto_charge=False,
        )

    async def _make_sub(self, plan=None, qty=1, price=100.0, auto_post=False, auto_charge=False,
                        token=None):
        Subscription = get_model("Subscription")
        plan = plan or self.monthly
        sub = await Subscription.create(
            contact=self.customer.id, company=self.company.id, currency=self.usd.id,
            recurring_plan=plan.id, journal=self.sale_journal.id,
            auto_post=auto_post, auto_charge=auto_charge,
            payment_token=token.id if token else None,
        )
        await sub.update(lines=[["create", {
            "product": self.variant.id, "description": "CloudDesk Pro",
            "charge_type": "Recurring", "quantity": qty, "unit_price": price,
        }]])
        return await get_model("Subscription").filter(id=sub.id).first()


class TestLifecycle(SubscriptionTestBase):
    async def test_confirm_no_trial_activates_and_bills(self):
        sub = await self._make_sub()
        await sub.action_confirm()
        sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("invoices").first()
        self.assertEqual(sub.state, "Active")
        self.assertTrue(sub.code and sub.code.startswith("SUB"))
        # In Advance → first invoice generated immediately.
        self.assertEqual(len(sub.invoices or []), 1)
        # An MRR "New" movement was logged.
        logs = await get_model("SubscriptionMrrLog").filter(
            subscription=sub.id, event_type="New"
        ).all()
        self.assertEqual(len(logs), 1)

    async def test_confirm_with_trial_defers_billing(self):
        sub = await self._make_sub(plan=self.annual)
        await sub.action_confirm()
        sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("invoices").first()
        self.assertEqual(sub.state, "Trial")
        self.assertEqual(len(sub.invoices or []), 0)
        self.assertEqual(sub.next_invoice_date, sub.trial_end_date)

    async def test_trial_expiry_activates_and_bills(self):
        sub = await self._make_sub(plan=self.annual)
        await sub.action_confirm()
        # Force the trial to have ended.
        await sub.update(trial_end_date=date.today() - timedelta(days=1))
        await get_model("Subscription").cron_process_trials()
        await self.run_jobs()
        sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("invoices").first()
        self.assertEqual(sub.state, "Active")
        self.assertEqual(len(sub.invoices or []), 1)

    async def test_pause_resume(self):
        """A pause pressed mid-period waits for the period's end: the paid days are kept, and
        the renewal pauses instead of billing (#251)."""
        Subscription = get_model("Subscription")
        FinancialDocument = get_model("FinancialDocument")
        sub = await self._make_sub()
        await sub.action_confirm()
        result = await sub.action_pause()
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual((sub.state, sub.pause_at_period_end), ("Active", True))
        self.assertEqual(result["type"], "notify")
        billed = await FinancialDocument.filter(subscription=sub.id).count()

        # The period ends: the renewal pauses instead of billing.
        await sub.update(next_invoice_date=await company_today(sub.company_id))
        await Subscription.cron_generate_invoices()
        await self.run_jobs()
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual((sub.state, sub.pause_at_period_end), ("Paused", False))
        self.assertEqual(sub.mrr, 0.0)
        self.assertEqual(await FinancialDocument.filter(subscription=sub.id).count(), billed)

        await sub.action_resume()
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual(sub.state, "Active")

    async def test_a_scheduled_pause_can_be_withdrawn(self):
        sub = await self._make_sub()
        await sub.action_confirm()
        await sub.action_pause()
        await (await get_model("Subscription").filter(id=sub.id).first()).action_resume()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual((sub.state, sub.pause_at_period_end), ("Active", False))

    async def test_an_arrears_period_is_billed_before_it_pauses(self):
        arrears = await get_model("RecurringPlan").create(
            name="Monthly in arrears (pause)", code="m_arrears_pause", interval_count=1,
            interval_unit="Month", billing_timing="In Arrears", auto_post=False, auto_charge=False,
        )
        Subscription = get_model("Subscription")
        sub = await self._make_sub(plan=arrears)
        await sub.action_confirm()
        await (await Subscription.filter(id=sub.id).first()).action_pause()
        sub = await Subscription.filter(id=sub.id).first()
        await sub.update(next_invoice_date=await company_today(sub.company_id))
        await Subscription.cron_generate_invoices()
        await self.run_jobs()
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual(sub.state, "Paused")
        self.assertEqual(await get_model("FinancialDocument").filter(subscription=sub.id).count(), 1,
                         "the used period is billed before the pause")

    async def test_churn_sets_reason_and_logs(self):
        sub = await self._make_sub()
        await sub.action_confirm()
        await sub.action_churn()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.state, "Cancelled")
        self.assertIsNotNone(sub.churn_date)
        logs = await get_model("SubscriptionMrrLog").filter(
            subscription=sub.id, event_type="Churn"
        ).all()
        self.assertEqual(len(logs), 1)


class TestChurnBillsTheLastPeriod(SubscriptionTestBase):
    """An In Arrears plan bills after the period, so the final invoice on churn is the only charge
    for the last one. A failure there used to be logged and the churn completed anyway — the
    period was never billed, silently."""

    async def test_a_failed_final_invoice_stops_the_churn(self):
        from unittest import mock

        arrears = await get_model("RecurringPlan").create(
            name="Monthly in arrears", code="m_arrears", interval_count=1, interval_unit="Month",
            billing_timing="In Arrears", auto_post=False, auto_charge=False,
        )
        sub = await self._make_sub(plan=arrears)
        await sub.action_confirm()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.state, "Active")

        async def failing(self, *args, **kwargs):
            raise UserError("The final invoice could not be created.")

        with mock.patch.object(type(sub), "generate_invoice", failing):
            with self.assertRaises(UserError):
                await sub.action_churn()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.state, "Active", "churned without billing its last period")


class TestScheduledBillingIsolation(SubscriptionTestBase):
    """The billing crons run every subscription in ONE transaction. Each subscription's billing
    must land whole or leave nothing, a failure must not reach the next one, and the failure must
    be written where staff look (the subscription's thread), not only in a log."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.integration = await get_model("Integration").create(
            name="Capturing Gateway", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), enabled=True,
        )
        cls.token = await get_model("PaymentToken").create(
            token_reference=f"tok_{uuid.uuid4().hex[:8]}", integration=cls.integration.id,
            contact=cls.customer.id, company=cls.company.id,
            payment_method_type="card", state="Active", verification_status="Verified",
        )

    async def _notes(self, sub):
        return await get_model("Message").filter(
            model="Subscription", document=sub.id, message_type="Note").all()

    async def test_a_failed_posting_leaves_no_invoice_and_does_not_stop_the_others(self):
        from unittest import mock

        Subscription = get_model("Subscription")
        FinancialDocument = get_model("FinancialDocument")
        bad = await self._make_sub(auto_post=True)
        good = await self._make_sub(auto_post=True)
        for sub in (bad, good):
            await sub.update(state="Active", next_invoice_date=date.today())
        original_post = FinancialDocument.post

        async def post(doc, *args, **kwargs):
            if doc.subscription_id == bad.id:
                raise UserError("Posting refused for this test.")
            return await original_post(doc, *args, **kwargs)

        with mock.patch.object(FinancialDocument, "post", post):
            await Subscription.cron_generate_invoices()
            await self.run_jobs()

        self.assertEqual(await FinancialDocument.filter(subscription=bad.id).count(), 0,
                         "a half-done invoice was left behind by the failed posting")
        self.assertEqual(await FinancialDocument.filter(subscription=good.id).count(), 1)
        bad = await Subscription.filter(id=bad.id).first()
        self.assertEqual(bad.next_invoice_date, date.today(), "the failed period was skipped")
        notes = await self._notes(bad)
        self.assertTrue(any("Posting refused" in (n.content or "") for n in notes),
                        "the failure is not on the subscription")

    async def test_a_failure_after_the_charge_never_charges_the_period_twice(self):
        from unittest import mock

        Subscription = get_model("Subscription")
        sub = await self._make_sub(auto_post=True, auto_charge=True, token=self.token)
        await sub.update(state="Active", next_invoice_date=date.today())

        async def captured(integration, transaction, token, amount):
            return {"status": "captured", "gateway_reference": f"ch_{uuid.uuid4().hex[:8]}"}

        calls = {"n": 0}
        original_net = type(sub)._current_recurring_net

        async def flaky_net(record, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("bookkeeping failed once")
            return await original_net(record, *args, **kwargs)

        integration_cls = type(await get_model("Integration").filter(id=self.integration.id).first())
        with mock.patch.object(integration_cls, "charge_saved_token", captured):
            with mock.patch.object(type(sub), "_current_recurring_net", flaky_net):
                await Subscription.cron_generate_invoices()
                await self.run_jobs()
            await Subscription.cron_generate_invoices()  # the next day's run
            await self.run_jobs()

        captured_txns = await get_model("PaymentTransaction").filter(
            payment_token=self.token.id, state="Captured").count()
        self.assertEqual(captured_txns, 1, "the same period was charged more than once")


class TestInvoiceGeneration(SubscriptionTestBase):
    async def test_generated_invoice_posts_with_resolved_account(self):
        sub = await self._make_sub(auto_post=True, qty=2, price=50.0)
        await sub.action_confirm()
        inv = await get_model("FinancialDocument").filter(
            subscription=sub.id
        ).prefetch_related("lines").first()
        self.assertIsNotNone(inv)
        self.assertEqual(inv.state, "Posted")
        self.assertEqual(len(inv.lines), 1)
        line = inv.lines[0]
        # Account resolved from the product category's income account.
        await line.fetch_related("account")
        self.assertEqual(line.account.id, self.income.id)
        self.assertEqual(line.quantity, 2)
        self.assertEqual(line.unit_price, 50.0)
        # Period stamped on the invoice.
        self.assertIsNotNone(inv.supply_date)

    async def test_next_invoice_date_advances(self):
        sub = await self._make_sub()
        await sub.action_confirm()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        # In Advance monthly: after the first (immediate) invoice, next is ~1 month out.
        self.assertGreater(sub.next_invoice_date, date.today())


class TestMrrNormalization(SubscriptionTestBase):
    async def test_monthly_vs_annual_normalize(self):
        monthly = await self._make_sub(plan=self.monthly, price=100.0)
        await monthly.action_confirm()
        monthly = await get_model("Subscription").filter(id=monthly.id).first()
        self.assertTrue(abs(monthly.mrr - 100.0) < 0.5, f"monthly MRR {monthly.mrr}")

        annual = await self._make_sub(plan=self.annual, price=1200.0)
        # Annual has a trial; push it active to read committed MRR.
        await annual.action_confirm()
        await annual.update(trial_end_date=date.today() - timedelta(days=1))
        await get_model("Subscription").cron_process_trials()
        await self.run_jobs()
        annual = await get_model("Subscription").filter(id=annual.id).first()
        # 1200/yr normalizes to ~100/mo.
        self.assertTrue(abs(annual.mrr - 100.0) < 1.0, f"annual MRR {annual.mrr}")


class TestProration(SubscriptionTestBase):
    async def test_upgrade_creates_adjustment_invoice(self):
        sub = await self._make_sub(auto_post=False, qty=1, price=100.0)
        await sub.action_confirm()
        base_count = await get_model("FinancialDocument").filter(subscription=sub.id).count()
        # Upgrade: bump the line quantity, then apply proration.
        await sub.fetch_related("lines")
        await sub.lines[0].update(quantity=2)
        await sub.action_apply_changes()
        new_count = await get_model("FinancialDocument").filter(subscription=sub.id).count()
        self.assertEqual(new_count, base_count + 1)


class TestProrationCreditUnderACitingRegime(SubscriptionTestBase):
    """Where the law requires a credit note to cite its invoice and say why, the proration credit
    a downgrade raises (and posts) by itself still posts: it names the invoice that billed the
    period and the subscription."""

    async def test_the_downgrade_credit_cites_the_period_invoice(self):
        from fullfinity.modules.invoicing.tests._citing_regime import require_credit_notes_to_cite_and_explain

        FinancialDocument = get_model("FinancialDocument")
        sub = await self._make_sub(auto_post=True, qty=2, price=100.0)
        await sub.action_confirm()
        billed = await FinancialDocument.filter(subscription=sub.id, type="Customer Invoice").first()
        await require_credit_notes_to_cite_and_explain(self.company.id)
        await sub.fetch_related("lines")
        await sub.lines[0].update(quantity=1)
        await (await get_model("Subscription").filter(id=sub.id).first()).action_apply_changes()
        credit = await FinancialDocument.filter(subscription=sub.id, type="Credit Note").first()
        self.assertEqual(credit.state, "Posted")
        self.assertEqual(credit.source_document, billed.number)
        self.assertTrue(credit.credit_reason)


class TestDunning(SubscriptionTestBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Integration = get_model("Integration")
        PaymentToken = get_model("PaymentToken")
        # A plain online-payment integration whose base charge_saved_token raises —
        # a deterministic "declined" for the dunning path.
        cls.integration = await Integration.create(
            name="Failing Gateway", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), enabled=True,
        )
        cls.token = await PaymentToken.create(
            token_reference=f"tok_{uuid.uuid4().hex[:8]}", integration=cls.integration.id,
            contact=cls.customer.id, company=cls.company.id,
            payment_method_type="card", state="Active", verification_status="Verified",
        )

    async def test_failed_charge_marks_past_due_then_churns(self):
        Subscription = get_model("Subscription")
        sub = await self._make_sub(auto_post=True, auto_charge=True, token=self.token)
        await sub.action_confirm()  # generates + attempts charge (fails) → attempt 1
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual(sub.billing_status, "Past Due")
        self.assertEqual(sub.dunning_attempts, 1)

        # Retry until the default 3 attempts are exhausted → churn (non_payment).
        for _ in range(2):
            await sub.update(last_dunning_date=None)  # clear the retry cooldown
            await Subscription.cron_dunning_retry()
            await self.run_jobs()
            sub = await Subscription.filter(id=sub.id).first()

        sub = await Subscription.filter(id=sub.id).prefetch_related("close_reason").first()
        self.assertEqual(sub.state, "Cancelled")
        self.assertTrue(sub.close_reason and sub.close_reason.code == "non_payment")


    async def test_the_retry_waits_out_its_cooldown_as_stored(self):
        """The retry reads the last attempt's time as the database returns it — naive UTC.

        The test above clears it to skip the cooldown, so it never reached the comparison; on a
        real server every retry after the first raised there, and a declined renewal was neither
        charged again nor churned.
        """
        Subscription = get_model("Subscription")
        sub = await self._make_sub(auto_post=True, auto_charge=True, token=self.token)
        await sub.action_confirm()  # attempt 1 declines → Past Due
        stored = datetime.now(timezone.utc).replace(tzinfo=None)

        await sub.update(last_dunning_date=stored - timedelta(days=1))
        await Subscription.cron_dunning_retry()
        await self.run_jobs()
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual(sub.dunning_attempts, 1, "retried inside the cooldown")

        await sub.update(last_dunning_date=stored - timedelta(days=5))
        await Subscription.cron_dunning_retry()
        await self.run_jobs()
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual(sub.dunning_attempts, 2, "the retry past its cooldown never ran")


class TestPaymentSafetyNet(SubscriptionTestBase):
    """A subscription must always DRIVE payment to a conclusion — no path silently yields free
    service. Two holes this closes: (1) a cardless free trial converting with auto-charge on, and
    (2) an unpaid invoice-pay subscription past its terms; both escalate into dunning."""

    async def _trial_card_plan(self):
        return await get_model("RecurringPlan").create(
            name="TrialCard", code=f"tc{uuid.uuid4().hex[:4]}", interval_count=1,
            interval_unit="Month", billing_timing="In Advance", trial_days=14,
            auto_post=True, auto_charge=True,
        )

    async def test_cardless_trial_confirms_then_duns_on_conversion(self):
        """Auto-charge on + a free trial: confirming is allowed with NO card (deferred), but at
        conversion the absent charge is a collection FAILURE → dunning, not a free Active sub."""
        Subscription = get_model("Subscription")
        plan = await self._trial_card_plan()
        sub = await self._make_sub(plan=plan, auto_post=True, auto_charge=True, token=None)
        # Would previously raise "no payment method"; a trial now defers that requirement.
        await sub.action_confirm()
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual(sub.state, "Trial")
        self.assertEqual(sub.billing_status, "Current")

        # Trial ends with still no card → convert + attempt to bill → dunning.
        await sub.update(trial_end_date=date.today())
        await Subscription.cron_process_trials()
        await self.run_jobs()
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual(sub.state, "Active")
        self.assertEqual(sub.billing_status, "Past Due")
        self.assertGreaterEqual(sub.dunning_attempts, 1)

    async def test_confirm_still_requires_card_when_billing_immediately(self):
        """The relaxation is trial-only: a non-trial auto-charge subscription still must have a card
        up front, so we never sign a customer up to service that cannot be charged."""
        sub = await self._make_sub(plan=self.monthly, auto_charge=True, token=None)
        with self.assertRaises(UserError):
            await sub.action_confirm()

    async def test_overdue_invoice_sweep_duns_manual_pay(self):
        """Invoice/manual-pay (auto_charge=False): an unpaid posted invoice past its due date is swept
        into dunning, so a non-paying account doesn't run free forever."""
        Subscription = get_model("Subscription")
        FinancialDocument = get_model("FinancialDocument")
        sub = await self._make_sub(plan=self.monthly, auto_post=True, auto_charge=False)
        await sub.action_confirm()  # In Advance → posts an unpaid invoice; stays Current (no charge)
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual(sub.billing_status, "Current")
        inv = await FinancialDocument.filter(subscription__id=sub.id, state="Posted").first()
        self.assertIsNotNone(inv)
        self.assertNotEqual(inv.payment_status, "Paid")

        # Not yet past due → no action. Force it overdue → swept to Past Due.
        await Subscription.cron_invoice_overdue()
        self.assertEqual((await Subscription.filter(id=sub.id).first()).billing_status, "Current")
        await inv.update(due_date=date(2000, 1, 1))
        await Subscription.cron_invoice_overdue()
        self.assertEqual((await Subscription.filter(id=sub.id).first()).billing_status, "Past Due")


class TestPortalSelfService(SubscriptionTestBase):
    """A customer manages their own subscription from the portal — as a portal user, with
    permissions enforced. Every step of these runs on behalf of someone who holds read-only
    access, so a lookup made before the method lifts it refuses the whole action."""

    async def _customer_login(self):
        portal = await get_model("Group").filter(identifier="core_portal").first()
        email = f"customer_{uuid.uuid4().hex[:6]}@portal.example"
        await get_model("User").create(
            name="Customer", email=email, state="Activated", contact=self.customer.id,
            default_company=self.company.id, groups=[["link", portal.id]])
        return email

    async def test_the_customer_cancels_their_own_subscription(self):
        sub = await self._make_sub()
        await sub.action_confirm()
        email = await self._customer_login()
        async with self.act_as_role("core_portal", email=email):
            mine = await get_model("Subscription").filter(id=sub.id).first()
            # The button opens the confirmation page; confirming there cancels.
            self.assertEqual((await mine.action_portal_cancel())["type"], "url")
            result = await mine.portal_cancel()
        self.assertEqual(result["color"], "green")
        sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("close_reason").first()
        self.assertEqual(sub.state, "Cancelled")
        self.assertEqual(sub.close_reason.code, "customer_cancellation")
        self.assertEqual(sub.next_invoice_amount, 0.0, "a cancelled subscription shows a bill to come")

    async def _pausable_plan(self, allowed=True):
        return (await get_model("RecurringPlan").create(
            name=f"Pausable {uuid.uuid4().hex[:4]}", code=f"p_{uuid.uuid4().hex[:6]}",
            interval_count=1, interval_unit="Month", billing_timing="In Advance",
            auto_post=False, auto_charge=False, customer_pause=allowed, pause_max_periods=3,
        ))[0]

    async def test_a_plan_that_does_not_allow_it_offers_no_pause(self):
        """#272: pausing is the plan's choice, not bundled into self-service."""
        sub = await self._make_sub(plan=await self._pausable_plan(allowed=False))
        await sub.action_confirm()
        email = await self._customer_login()
        async with self.act_as_role("core_portal", email=email):
            mine = await get_model("Subscription").filter(id=sub.id).first()
            self.assertFalse(mine.customer_may_pause)
            with self.assertRaises(AccessError):
                await mine.action_portal_pause()
            with self.assertRaises(AccessError):
                await mine.portal_pause(1)

    async def test_the_customer_pauses_for_a_chosen_length_and_it_resumes_on_its_own(self):
        Subscription = get_model("Subscription")
        sub = await self._make_sub(plan=await self._pausable_plan())
        await sub.action_confirm()
        sub = await Subscription.filter(id=sub.id).first()
        pause_starts = sub.next_invoice_date
        email = await self._customer_login()
        async with self.act_as_role("core_portal", email=email):
            mine = await Subscription.filter(id=sub.id).first()
            self.assertTrue(mine.customer_may_pause)
            with self.assertRaises(UserError):
                await mine.portal_pause(4)   # longer than the plan allows
            await mine.portal_pause(2)
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual((sub.state, sub.pause_at_period_end), ("Active", True))
        self.assertEqual(sub.resume_date, pause_starts + relativedelta(months=2))

        # The period ends: paused. The resume date comes: running and billing again.
        await sub.update(next_invoice_date=await company_today(sub.company_id))
        await Subscription.cron_generate_invoices()
        await self.run_jobs()
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual(sub.state, "Paused")
        await sub.update(resume_date=await company_today(sub.company_id))
        await Subscription.cron_resume_paused()
        await self.run_jobs()
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual((sub.state, sub.resume_date), ("Active", None))
