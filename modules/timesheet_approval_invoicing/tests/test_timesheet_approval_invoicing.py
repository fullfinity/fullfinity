# SPDX-License-Identifier: Apache-2.0
"""Only approved time is billable — and approval must not disturb the billing freeze.

Two independent layers now freeze the same model: `timesheet_invoicing` contributes the
"invoiced" rule, `timesheet_approval` the "submitted"/"approved" ones. Each declares only its
own rule and they merge by id, so neither can drop the other's freeze.
`test_invoiced_time_is_still_frozen` is the regression guard for exactly that.
"""

import uuid
from datetime import date

from fullfinity.engine.base import get_model, UserError, Q
from fullfinity.engine.testing import TestCase


class ApprovalBillingBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Company = get_model("Company")
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        cls.company = await Company.filter().first()
        await cls.company.fetch_related("currency")
        cls.currency = cls.company.currency or await Currency.filter().first()
        cls.customer = await Contact.create(name="Approval Billing Customer", is_customer=True)

        receivable = await Account.create(
            name="AR - TAB", code=f"12-TAB-{str(uuid.uuid4())[:6]}", type="Receivable", reconcile=True
        )
        seq = await Sequence.create(
            identifier=f"tab_inv_{str(uuid.uuid4())[:8]}", prefix="TAB-", size=4, next_number=1
        )
        cls.journal = await Journal.create(
            name="Sales - TAB", type="Sale", default_account=receivable.id,
            company=cls.company.id, currency=cls.currency.id, numbering_sequence=seq.id,
        )

    async def _entry(self, hours=4.0):
        """Owned by the timesheet_user role — `timesheet_own_rule` scopes a user to their own
        rows, so an entry created by the ambient test admin would be refused by the record rule
        inside `act_as_role`, before either freeze layer could refuse anything itself."""
        return (await get_model("Timesheet").create(
            date=date(2026, 3, 2), hours=hours, description="Consulting", company=self.company.id,
            user=await self.role_user("timesheet_user_group"),
        ))[0]

    async def _approved_entry(self, hours=4.0):
        Timesheet = get_model("Timesheet")
        entry = await self._entry(hours)
        await Timesheet.action_submit([entry])
        await Timesheet.action_approve([await Timesheet.filter(id=entry.id).first()])
        return await Timesheet.filter(id=entry.id).first()

    async def _invoice_line(self, hours=4.0):
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        invoice = (await FinancialDocument.create(
            type="Customer Invoice", contact=self.customer, company=self.company,
            currency=self.currency, journal=self.journal, date=date.today(), due_date=date.today(),
        ))[0]
        return (await FinancialDocumentLine.create(
            financial_document=invoice, description="Consulting hours",
            quantity=hours, unit_price=150.0,
        ))[0]


class TestBillableGate(ApprovalBillingBase):
    async def _billable_ids(self):
        Timesheet = get_model("Timesheet")
        rows = await Timesheet.filter(Timesheet.billable_filter() & Q(company__id__eq=self.company.id)).all()
        return {r.id for r in rows}

    async def test_unapproved_time_is_not_billable(self):
        entry = await self._entry()
        self.assertNotIn(entry.id, await self._billable_ids())

    async def test_submitted_but_unapproved_time_is_not_billable(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        self.assertNotIn(entry.id, await self._billable_ids())

    async def test_approved_time_is_billable(self):
        entry = await self._approved_entry()
        self.assertIn(entry.id, await self._billable_ids())

    async def test_sent_back_time_is_not_billable(self):
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        await Timesheet.action_submit([entry])
        await Timesheet.action_reject([await Timesheet.filter(id=entry.id).first()])
        self.assertNotIn(entry.id, await self._billable_ids())

    async def test_non_billable_approved_time_stays_out(self):
        """Approval doesn't override the billable flag — both conditions must hold."""
        Timesheet = get_model("Timesheet")
        entry = await self._approved_entry()
        # Tests run elevated, so the freeze doesn't block staging this fixture.
        await Timesheet.update([entry], is_billable=False)
        self.assertNotIn(entry.id, await self._billable_ids())


class TestFreezeComposition(ApprovalBillingBase):
    async def test_invoiced_time_is_still_frozen(self):
        """REGRESSION: installing approval must not lift the billing layer's freeze.

        Approval contributes its own rules rather than rewriting the billing rule, so the
        invoiced freeze survives installing it.
        """
        Timesheet = get_model("Timesheet")
        entry = await self._entry()
        line = await self._invoice_line()
        await Timesheet.update([entry], invoice_line=line.id)
        invoiced = await Timesheet.filter(id=entry.id).bypass_cache().first()
        self.assertTrue(invoiced.invoiced)
        async with self.act_as_role("timesheet_user_group"):
            with self.assertRaises(UserError):
                await Timesheet.update([invoiced], hours=99.0)

    async def test_approved_time_is_frozen_too(self):
        Timesheet = get_model("Timesheet")
        entry = await self._approved_entry()
        async with self.act_as_role("timesheet_user_group"):
            with self.assertRaises(UserError):
                await Timesheet.update([entry], hours=99.0)


class TestReopenGuard(ApprovalBillingBase):
    async def test_cannot_reopen_invoiced_time(self):
        """Approval is undoable right up until the hours become a billed fact."""
        Timesheet = get_model("Timesheet")
        entry = await self._approved_entry()
        line = await self._invoice_line()
        await Timesheet.update([entry], invoice_line=line.id)
        invoiced = await Timesheet.filter(id=entry.id).bypass_cache().first()
        with self.assertRaises(UserError):
            await Timesheet.action_reopen([invoiced])

    async def test_can_reopen_uninvoiced_approved_time(self):
        Timesheet = get_model("Timesheet")
        entry = await self._approved_entry()
        await Timesheet.action_reopen([entry])
        self.assertEqual((await Timesheet.filter(id=entry.id).first()).approval_state, "Draft")


class TestRuleComposition(ApprovalBillingBase):
    """The merge itself: rules from separate modules coexist and stay individually targetable."""

    def _rules(self):
        return get_model("Timesheet")._controlled_edits

    async def test_both_modules_rules_survive_composition(self):
        ids = {rule["id"] for rule in self._rules()}
        self.assertIn("invoiced", ids, "billing's rule was dropped when approval was installed")
        self.assertTrue({"approved", "submitted"} <= ids, "approval's rules were dropped")

    async def test_each_rule_keeps_its_own_exemptions(self):
        by_id = {rule["id"]: rule for rule in self._rules()}
        # Billing exempts the invoice link; approval exempts the workflow fields. Neither
        # inherited the other's — they are separate rules, not one merged blob.
        self.assertIn("invoice_line", by_id["invoiced"]["exclusions"])
        self.assertNotIn("invoice_line", by_id["approved"]["exclusions"])
        self.assertIn("approval_state", by_id["approved"]["exclusions"])
        self.assertNotIn("approval_state", by_id["invoiced"]["exclusions"])

    async def test_exemptions_union_across_matching_rules(self):
        """Time that is BOTH approved and invoiced is frozen by two rules at once.

        A field must stay writable if EITHER matching rule exempts it. Intersecting instead
        would freeze everything the moment two rules overlap — and in the real flow that
        breaks crediting an invoice, which has to clear `invoice_line` on approved time.
        `approval_state` is exempted by approval's rule and not by billing's, so it is the
        discriminator between the two semantics.
        """
        Timesheet = get_model("Timesheet")
        entry = await self._approved_entry()
        line = await self._invoice_line()
        await Timesheet.update([entry], invoice_line=line.id)
        both = await Timesheet.filter(id=entry.id).bypass_cache().first()
        self.assertTrue(both.invoiced)
        self.assertEqual(both.approval_state, "Approved")
        async with self.act_as_role("timesheet_user_group"):
            # Exempted by approval's rule, though billing's rule (also matching) does not.
            await Timesheet.update([both], approval_state="Draft")
            # Exempted by neither rule.
            with self.assertRaises(UserError):
                await Timesheet.update([both], hours=99.0)

    async def test_rules_carry_messages(self):
        """Each rule explains itself — that's what the UI shows and the error raises."""
        for rule in self._rules():
            if rule["id"] in ("invoiced", "approved", "submitted"):
                self.assertTrue(rule.get("message"), f"rule {rule['id']} has no message")
