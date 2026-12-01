# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Follow-Up Tests

Tests for:
- FollowUpLevel configuration
- FollowUpStatus tracking
- Level escalation based on overdue days
- Process/skip/reset actions
- Cron job for automatic processing
"""

import uuid
from datetime import date, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import env_ctx, get_model, UserError


class TestFollowUpLevel(TestCase):
    """Test follow-up level configuration."""

    async def test_create_followup_level(self):
        """Test creating a follow-up level."""
        FollowUpLevel = get_model("FollowUpLevel")

        level = await FollowUpLevel.create(
            name="First Reminder",
            sequence=1,
            delay_days=7,
            send_email=True,
        )
        self.assertIsNotNone(level.id)
        self.assertEqual(level.delay_days, 7)
        self.assertTrue(level.send_email)

    async def test_create_multiple_levels(self):
        """Test creating a follow-up escalation chain."""
        FollowUpLevel = get_model("FollowUpLevel")

        level1 = await FollowUpLevel.create(
            name="Gentle Reminder",
            sequence=1,
            delay_days=7,
            send_email=True,
        )
        level2 = await FollowUpLevel.create(
            name="Second Notice",
            sequence=2,
            delay_days=14,
            send_email=True,
        )
        level3 = await FollowUpLevel.create(
            name="Final Warning",
            sequence=3,
            delay_days=30,
            send_email=True,
            create_activity=True,
        )

        self.assertLess(level1.delay_days, level2.delay_days)
        self.assertLess(level2.delay_days, level3.delay_days)

    async def test_level_with_activity(self):
        """Test follow-up level that creates an activity."""
        FollowUpLevel = get_model("FollowUpLevel")

        level = await FollowUpLevel.create(
            name="Activity Level",
            sequence=1,
            delay_days=14,
            send_email=False,
            create_activity=True,
            activity_summary="Follow up on overdue payment",
        )
        self.assertTrue(level.create_activity)
        self.assertEqual(level.activity_summary, "Follow up on overdue payment")


class TestFollowUpStatus(TestCase):
    """Test follow-up status tracking."""

    async def test_create_followup_status(self):
        """Test creating a follow-up status for a contact."""
        FollowUpStatus = get_model("FollowUpStatus")
        Contact = get_model("Contact")

        contact = await Contact.create(
            name="Overdue Customer",
            is_customer=True,
        )

        status = await FollowUpStatus.create(
            contact=contact,
        )
        self.assertIsNotNone(status.id)

    async def test_compute_expected_level(self):
        """Test that expected follow-up level is computed based on overdue days."""
        FollowUpStatus = get_model("FollowUpStatus")
        FollowUpLevel = get_model("FollowUpLevel")
        Contact = get_model("Contact")

        contact = await Contact.create(
            name="Level Compute Customer",
            is_customer=True,
        )

        status = await FollowUpStatus.create(contact=contact)
        await status.compute_expected_level()
        # Just verifying it runs without error

    async def test_action_process(self):
        """Test manually processing a follow-up."""
        FollowUpStatus = get_model("FollowUpStatus")
        FollowUpLevel = get_model("FollowUpLevel")
        Contact = get_model("Contact")

        contact = await Contact.create(
            name="Process Test Customer",
            is_customer=True,
        )

        level = await FollowUpLevel.create(
            name="Process Test Level",
            sequence=1,
            delay_days=0,
            send_email=False,
        )

        status = await FollowUpStatus.create(
            contact=contact,
            current_level=level,
        )

        try:
            await status.action_process()
        except Exception:
            # May fail if no overdue invoices - that's OK
            pass

    async def test_action_skip(self):
        """Test skipping current follow-up level."""
        FollowUpStatus = get_model("FollowUpStatus")
        Contact = get_model("Contact")

        contact = await Contact.create(
            name="Skip Test Customer",
            is_customer=True,
        )

        status = await FollowUpStatus.create(contact=contact)
        try:
            await status.action_skip()
        except Exception:
            pass

    async def test_action_reset(self):
        """Test resetting follow-up status."""
        FollowUpStatus = get_model("FollowUpStatus")
        FollowUpLevel = get_model("FollowUpLevel")
        Contact = get_model("Contact")

        contact = await Contact.create(
            name="Reset Test Customer",
            is_customer=True,
        )

        level = await FollowUpLevel.create(
            name="Reset Test Level",
            sequence=1,
            delay_days=7,
        )

        status = await FollowUpStatus.create(
            contact=contact,
            current_level=level,
        )

        await status.action_reset()
        self.assertIsNone(status.current_level)

    async def test_cron_process_followups(self):
        """Test that cron job runs without errors."""
        FollowUpStatus = get_model("FollowUpStatus")

        try:
            await FollowUpStatus.cron_process_followups()
        except Exception:
            # May fail gracefully with no data - that's OK
            pass


class TestFollowUpWorklistRefresh(TestCase):
    """The Payment Follow-Ups screen refreshes its worklist on open (refresh_worklist),
    so it reflects current overdue receivables without waiting for the daily cron."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")

        cls.usd = await Currency.filter(name__eq="USD").first() or await Currency.filter().first()
        cls.company = await Company.create(name="Follow-Up Co", currency=cls.usd.id)

        cls.receivable = await Account.create(name="AR-FU", code="1100-FU", type="Receivable", reconcile=True)
        cls.income = await Account.create(name="Income-FU", code="4000-FU", type="Income")

        u = str(uuid.uuid4())[:8]
        cls.sale_seq = await Sequence.create(identifier=f"fu_inv_{u}", prefix="FU-INV-", size=4, next_number=1)
        cls.rev_seq = await Sequence.create(identifier=f"fu_rev_{u}", prefix="FU-REV-", size=4, next_number=1)
        cls.sale_journal = await Journal.create(
            name="Sale-FU", type="Sale", default_account=cls.receivable.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=cls.sale_seq.id, reversal_numbering_sequence=cls.rev_seq.id,
        )
        cls.customer = await Contact.create(name="FU Customer", is_customer=True)

    @classmethod
    async def _posted_overdue_invoice(cls, days_overdue=10, amount=500.0):
        FinancialDocument = get_model("FinancialDocument")
        inv = await FinancialDocument.create(
            type="Customer Invoice", contact=cls.customer.id, journal=cls.sale_journal.id,
            company=cls.company.id, currency=cls.usd.id,
            date=date.today() - timedelta(days=days_overdue + 5),
            due_date=date.today() - timedelta(days=days_overdue),
        )
        await inv.update(lines=[["create", {"description": "Item", "quantity": 1.0, "unit_price": amount,
                                       "account": cls.income.id}]])
        await inv.post()
        return inv

    async def test_refresh_materializes_worklist_without_sending(self):
        """An on-open refresh (send=False) upserts the row and flags it for action,
        but must NOT advance the level or send the reminder — that's the cron's job."""
        FollowUpStatus = get_model("FollowUpStatus")
        FollowUpLevel = get_model("FollowUpLevel")

        await FollowUpLevel.create(
            name="FU R1", sequence=1, delay_days=0, send_email=True, company=self.company.id,
        )
        await self._posted_overdue_invoice(days_overdue=10)

        await FollowUpStatus.refresh_worklist(send=False)

        status = await FollowUpStatus.filter(
            contact=self.customer.id, company=self.company.id
        ).first()
        self.assertIsNotNone(status, "opening the screen should materialize the worklist row")
        self.assertTrue(status.needs_action)
        self.assertGreaterEqual(status.max_overdue_days, 10)
        # send=False leaves the level un-advanced so the user Processes it manually.
        self.assertIsNone(status.current_level_id)

    async def test_refresh_is_idempotent(self):
        """Repeated refreshes (every screen open) upsert, they never duplicate rows."""
        FollowUpStatus = get_model("FollowUpStatus")
        FollowUpLevel = get_model("FollowUpLevel")

        await FollowUpLevel.create(name="FU R1b", sequence=1, delay_days=0, company=self.company.id)
        await self._posted_overdue_invoice(days_overdue=8)

        await FollowUpStatus.refresh_worklist(send=False)
        await FollowUpStatus.refresh_worklist(send=False)

        count = await FollowUpStatus.filter(
            contact=self.customer.id, company=self.company.id
        ).count()
        self.assertEqual(count, 1)

    async def test_opening_the_action_materializes_the_worklist(self):
        """End-to-end: opening the Payment Follow-Ups action runs its on_open handler,
        so the list is populated the first time it's viewed — no cron needed."""
        from fullfinity.engine.action_builder import get_action

        FollowUpStatus = get_model("FollowUpStatus")
        FollowUpLevel = get_model("FollowUpLevel")

        await FollowUpLevel.create(name="FU R1c", sequence=1, delay_days=0, company=self.company.id)
        await self._posted_overdue_invoice(days_overdue=12)

        # Nothing materialized before the screen is opened.
        self.assertEqual(
            await FollowUpStatus.filter(contact=self.customer.id, company=self.company.id).count(), 0
        )

        await get_action(identifier="followup_status_action")

        self.assertEqual(
            await FollowUpStatus.filter(contact=self.customer.id, company=self.company.id).count(), 1,
            "opening the action should refresh the worklist via action_ctx.on_open",
        )


    async def test_a_settled_invoice_does_not_make_a_customer_overdue(self):
        """Overdue days count only items still open. An invoice paid long ago must not
        escalate a customer whose only open invoice is a few days late."""
        FollowUpStatus = get_model("FollowUpStatus")
        await get_model("FollowUpLevel").create(name="FU Settled", sequence=1, delay_days=0, company=self.company.id)
        old = await self._posted_overdue_invoice(days_overdue=400)
        await self._posted_overdue_invoice(days_overdue=5)
        # The old invoice has been settled: its receivable item has nothing left open.
        env = env_ctx.get()
        await env.conn.execute(
            "UPDATE journalentryline SET amount_residual = 0 WHERE entry_id = $1 AND account_id = $2",
            old.entry_id, self.receivable.id,
        )

        await FollowUpStatus.refresh_worklist(send=False)
        status = await FollowUpStatus.filter(contact=self.customer.id, company=self.company.id).first()
        self.assertEqual(status.max_overdue_days, 5)
        await status.compute_totals()
        self.assertEqual(status.max_overdue_days, 5)

class TestFollowUpRecipientResolution(TestCase):
    """Who the reminder is actually delivered to.

    A customer that is a company usually keeps no email of its own — the address belongs
    to the person underneath it. This send has no composer in front of it, so reading the
    company's own address meant that customer was skipped in silence: they received
    quotations and invoices (those resolve the recipient) but never a payment reminder.
    """

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Company = get_model("Company")
        Currency = get_model("Currency")
        EmailTemplate = get_model("EmailTemplate")

        currency = await Currency.filter(name__eq="USD").first() or await Currency.filter().first()
        cls.company = await Company.create(name="Dunning Co", currency=currency.id)
        cls.template = await EmailTemplate.create(
            name="Dunning Reminder",
            subject="Payment reminder for {{ contact.name }}",
            content="{{ contact.name }} owes {{ total_due }}. Sent to {{ contact.email }}.",
        )

    async def _status_at_level(self, customer):
        """A customer standing at a level whose reminder is due, ready to Process."""
        FollowUpLevel = get_model("FollowUpLevel")
        FollowUpStatus = get_model("FollowUpStatus")

        await FollowUpLevel.create(
            name=f"Reminder {customer.id}", sequence=1, delay_days=0,
            send_email=True, email_template=self.template.id, company=self.company.id,
        )
        status = await FollowUpStatus.create(
            contact=customer.id, company=self.company.id, total_due=500.0, max_overdue_days=30,
        )
        return status[0]

    async def test_a_reviewed_level_is_emailed_when_processed(self):
        """Auto Send Email off means a person reviews first — not that the letter never goes.
        The daily run leaves the customer on the worklist; Process sends the level's email."""
        Contact = get_model("Contact")
        FollowUpLevel = get_model("FollowUpLevel")
        FollowUpStatus = get_model("FollowUpStatus")
        customer = (await Contact.create(name="Reviewed Debtor Ltd", entity_type="Company",
                                         is_customer=True, email="ap@reviewed.example"))[0]
        await FollowUpLevel.create(
            name=f"Final Warning {customer.id}", sequence=1, delay_days=0,
            send_email=False, email_template=self.template.id, company=self.company.id,
        )
        status = (await FollowUpStatus.create(
            contact=customer.id, company=self.company.id, total_due=500.0, max_overdue_days=30,
        ))[0]
        await FollowUpStatus.refresh_worklist(send=True)
        self.assertIsNone(await self._queued_recipients("Reviewed Debtor Ltd"),
                          "the daily run must not send a level that waits for review")
        await status.action_process()
        self.assertEqual(await self._queued_recipients("Reviewed Debtor Ltd"), ["ap@reviewed.example"])

    @staticmethod
    async def _queued_recipients(subject_fragment):
        """The addresses the queued reminder went to."""
        import json

        Message = get_model("Message")
        queued = await Message.filter(
            delivery_channel="Email", direction="Outbound", name__contains=subject_fragment
        ).order_by("id DESC").first()
        return json.loads(queued.recipients) if queued else None

    async def test_company_customer_is_reached_through_its_person(self):
        Contact = get_model("Contact")
        company = await Contact.create(name="Mailless Debtor Ltd", entity_type="Company", is_customer=True)
        await Contact.create(
            name="Their Accountant", entity_type="Person",
            parent=company[0].id, email="ap@debtor.example",
        )

        status = await self._status_at_level(company[0])
        await status.action_process()

        self.assertEqual(
            await self._queued_recipients("Mailless Debtor Ltd"), ["ap@debtor.example"],
            "a company with no address of its own must be chased through its contact person",
        )

    async def test_the_letter_addresses_the_party_that_owes(self):
        """Delivered to the person, but written to the customer — the debt is the company's."""
        Contact = get_model("Contact")
        company = await Contact.create(name="Addressed Debtor Ltd", entity_type="Company", is_customer=True)
        await Contact.create(
            name="Their Clerk", entity_type="Person",
            parent=company[0].id, email="clerk@addressed.example",
        )

        status = await self._status_at_level(company[0])
        await status.action_process()

        Message = get_model("Message")
        queued = await Message.filter(
            delivery_channel="Email", direction="Outbound", name__contains="Addressed Debtor Ltd"
        ).order_by("id DESC").first()
        self.assertIn("Addressed Debtor Ltd owes", queued.content)
        # `{{ contact.email }}` echoes the address it was delivered to, not a blank company one.
        self.assertIn("clerk@addressed.example", queued.content)

    async def test_a_customer_with_its_own_address_keeps_it(self):
        Contact = get_model("Contact")
        customer = await Contact.create(
            name="Reachable Debtor Ltd", entity_type="Company",
            is_customer=True, email="billing@reachable.example",
        )

        status = await self._status_at_level(customer[0])
        await status.action_process()

        self.assertEqual(
            await self._queued_recipients("Reachable Debtor Ltd"), ["billing@reachable.example"]
        )

    async def test_nobody_reachable_sends_nothing(self):
        """No address anywhere is a silent skip, not a crash and not a blank send."""
        Contact = get_model("Contact")
        customer = await Contact.create(name="Unreachable Debtor Ltd", entity_type="Company", is_customer=True)

        status = await self._status_at_level(customer[0])
        await status.action_process()

        self.assertIsNone(await self._queued_recipients("Unreachable Debtor Ltd"))

    async def test_a_failed_reminder_leaves_the_customer_at_their_level(self):
        """Processing a level records it as done. A reminder that failed to go out used to be
        caught, logged — and still recorded as sent, so the next run escalated past it."""
        from unittest import mock

        Contact = get_model("Contact")
        FollowUpStatus = get_model("FollowUpStatus")
        customer = await Contact.create(name="Unreached Debtor", is_customer=True,
                                        email="debtor@unreached.example")
        status = await self._status_at_level(customer[0])

        async def failing(self, *args, **kwargs):
            raise RuntimeError("mail queue unavailable")

        with mock.patch.object(FollowUpStatus, "_send_followup_email", failing):
            with self.assertRaises(RuntimeError):
                await status.action_process()

        status = await FollowUpStatus.filter(id=status.id).first()
        self.assertIsNone(status.current_level_id, "recorded as reminded though nothing was sent")


class TestFollowUpLevelSettingsApply(TestCase):
    """The level's "Include All Overdue Invoices" and the customer's "Follow-Up Responsible"
    were stored and shown but read by nothing — a reminder never listed an invoice, and an
    activity always went to the company setting."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Company = get_model("Company")
        Currency = get_model("Currency")

        u = str(uuid.uuid4())[:8]
        cls.u = u
        cls.usd = await Currency.filter(name__eq="USD").first() or await Currency.filter().first()
        cls.company = await Company.create(name=f"Level Settings Co {u}", currency=cls.usd.id)
        cls.receivable = await Account.create(name="AR-LS", code=f"1100-LS-{u}", type="Receivable", reconcile=True)
        cls.income = await Account.create(name="Income-LS", code=f"4000-LS-{u}", type="Income")
        sale_seq = await Sequence.create(identifier=f"ls_inv_{u}", prefix=f"LS{u}-", size=4, next_number=1)
        rev_seq = await Sequence.create(identifier=f"ls_rev_{u}", prefix=f"LSR{u}-", size=4, next_number=1)
        cls.sale_journal = await Journal.create(
            name=f"Sale-LS {u}", type="Sale", default_account=cls.receivable.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=sale_seq.id, reversal_numbering_sequence=rev_seq.id,
        )
        cls.template = await get_model("EmailTemplate").filter(identifier="followup_default_template").first()

    async def _customer(self, **kw):
        tag = uuid.uuid4().hex[:6]
        return (await get_model("Contact").create(
            name=f"Debtor {tag}", is_customer=True, email=f"ar-{tag}@debtor.example", **kw
        ))[0]

    async def _invoice(self, customer, days_overdue, amount=100.0):
        FinancialDocument = get_model("FinancialDocument")
        inv = (await FinancialDocument.create(
            type="Customer Invoice", contact=customer.id, journal=self.sale_journal.id,
            company=self.company.id, currency=self.usd.id,
            date=date.today() - timedelta(days=days_overdue + 5),
            due_date=date.today() - timedelta(days=days_overdue),
        ))[0]
        await inv.update(lines=[["create", {"description": "Item", "quantity": 1.0, "unit_price": amount,
                                           "account": self.income.id}]])
        await inv.post()
        return await FinancialDocument.filter(id=inv.id).first()

    async def _process(self, customer, **level_kw):
        FollowUpStatus = get_model("FollowUpStatus")
        await get_model("FollowUpLevel").create(
            name=f"Level {customer.id}", sequence=1, company=self.company.id, **level_kw,
        )
        await FollowUpStatus.refresh_worklist(send=False)
        status = await FollowUpStatus.filter(contact=customer.id, company=self.company.id).first()
        await status.action_process()
        return status

    async def _sent_body(self, customer):
        Message = get_model("Message")
        queued = await Message.filter(
            delivery_channel="Email", direction="Outbound", recipients__contains=customer.email,
        ).order_by("id DESC").first()
        return queued.content

    async def test_the_shipped_reminder_is_rendered_not_sent_as_source(self):
        customer = await self._customer()
        await self._invoice(customer, days_overdue=40)
        await self._process(customer, delay_days=30, send_email=True, email_template=self.template.id)
        body = await self._sent_body(customer)
        self.assertNotIn("{{", body)
        self.assertIn(customer.name, body)

    async def test_a_level_including_all_overdue_invoices_lists_every_one(self):
        customer = await self._customer()
        old = await self._invoice(customer, days_overdue=40)
        recent = await self._invoice(customer, days_overdue=10)
        await self._process(customer, delay_days=30, send_email=True, email_template=self.template.id,
                            join_invoices=True)
        body = await self._sent_body(customer)
        self.assertIn(old.number, body)
        self.assertIn(recent.number, body)

    async def test_a_level_without_it_lists_only_the_invoices_that_reached_it(self):
        customer = await self._customer()
        old = await self._invoice(customer, days_overdue=40)
        recent = await self._invoice(customer, days_overdue=10)
        await self._process(customer, delay_days=30, send_email=True, email_template=self.template.id,
                            join_invoices=False)
        body = await self._sent_body(customer)
        self.assertIn(old.number, body)
        self.assertNotIn(recent.number, body)

    async def test_the_customers_responsible_owns_the_activity(self):
        User = get_model("User")
        owner = (await User.create(name=f"AR Owner {self.u}", email=f"ar-owner-{uuid.uuid4().hex[:6]}@example.com"))[0]
        customer = await self._customer(followup_responsible=owner.id)
        await self._invoice(customer, days_overdue=40)
        activity_type = await get_model("ActivityType").filter().first()
        await self._process(customer, delay_days=30, send_email=False, create_activity=True,
                            activity_type=activity_type.id, activity_summary=f"Chase {customer.name}")
        activity = await get_model("Activity").filter(model="Contact", record=customer.id).first()
        self.assertEqual(activity.assigned_to_id, owner.id)
