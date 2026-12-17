# SPDX-License-Identifier: Apache-2.0
"""Billable support — timesheet rollup, contract draw-down, and billable→invoice.

The invoice path is exercised end-to-end (it really creates a FinancialDocument + line and
marks the time invoiced), since 'turns time into an invoice' is the whole point.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, Q, UserError


class SaleBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        Team = get_model("HelpdeskTeam")
        cls.team = await Team.filter(name="Support").first()
        if not cls.team:
            cls.team = (await Team.create(name="Support"))[0]

    async def _contact(self, name):
        return (await get_model("Contact").create(name=name, email=f"{name}-{uuid.uuid4().hex[:6]}@x.com"))[0]

    async def _ticket(self, contact=None, **vals):
        vals.setdefault("name", "Billable ticket")
        vals.setdefault("team", self.team)
        if contact:
            vals["contact"] = contact
        return (await get_model("HelpdeskTicket").create(**vals))[0]

    async def _log(self, ticket, hours, billable=True):
        Timesheet = get_model("Timesheet")
        ts = (await Timesheet.create(
            ticket=ticket, hours=hours, is_billable=billable, description="work"
        ))[0]
        # When timesheet_approval is co-installed it enforces approve-before-bill, so approve
        # here to exercise the real billing flow. No-op in this module's own isolation (the
        # field isn't present); non-billable time stays excluded via is_billable regardless.
        if "approval_state" in Timesheet._fields:
            await ts.update(approval_state="Approved")
        return ts


class TestTimesheetRollup(SaleBase):
    async def test_billable_hours_rolls_up(self):
        ticket = await self._ticket()
        await self._log(ticket, 2.0, billable=True)
        await self._log(ticket, 1.5, billable=True)
        await self._log(ticket, 3.0, billable=False)  # non-billable excluded
        ticket = await get_model("HelpdeskTicket").filter(id=ticket.id).first()
        self.assertEqual(ticket.billable_hours, 3.5)


class TestContractDrawdown(SaleBase):
    async def test_contract_usage_and_remaining(self):
        customer = await self._contact("cust")
        contract = (await get_model("HelpdeskContract").create(
            name="Pack", contact=customer, hours_purchased=10.0
        ))[0]
        ticket = await self._ticket(contact=customer, contract=contract)
        await self._log(ticket, 4.0, billable=True)
        await self._log(ticket, 1.0, billable=False)  # not drawn down
        contract = await get_model("HelpdeskContract").filter(id=contract.id).first()
        self.assertEqual(contract.hours_used, 4.0)
        self.assertEqual(contract.hours_remaining, 6.0)


class TestInvoicing(SaleBase):
    async def _service_product(self):
        # Reuse any existing variant; create a minimal product if none exists.
        Variant = get_model("ProductVariant")
        v = await Variant.filter().first()
        if v:
            return v
        product = (await get_model("Product").create(name="Support Hour", type="Service"))[0]
        return await Variant.filter(product=product.id).first()

    async def test_create_invoice_from_billable_time(self):
        customer = await self._contact("inv_cust")
        variant = await self._service_product()
        if not variant:
            self.skipTest("no product variant available")

        company = await get_model("Company").filter().first()
        Journal = get_model("Journal")
        journal = await Journal.filter(type="Sale", company=company).first()
        if not journal:
            self.skipTest("no sales journal configured in test DB")
        if not await get_model("Account").filter(type="Income", companies__in=[company]).first():
            self.skipTest("no income account configured in test DB")

        ticket = await self._ticket(contact=customer, company=company)
        await ticket.update(service_product=variant, rate_per_hour=120.0)
        await self._log(ticket, 2.0, billable=True)
        await self._log(ticket, 1.0, billable=True)

        invoice = await ticket._create_invoice()
        self.assertIsNotNone(invoice)
        self.assertEqual(invoice.type, "Customer Invoice")

        Line = get_model("FinancialDocumentLine")
        lines = await Line.filter(financial_document=invoice.id).all()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].quantity, 3.0)

        # The billed time is now linked to the invoice line.
        billed = await get_model("Timesheet").filter(ticket=ticket.id, invoice_line__isnull=False).all()
        self.assertEqual(len(billed), 2)

        # Re-invoicing finds nothing left.
        with self.assertRaises(UserError):
            await ticket._create_invoice()


    async def test_invoice_is_dated_by_the_company_day(self):
        """The invoice drafted from billable time is dated by its company's day, not the
        server's (the moved clock is the company's only)."""
        from datetime import date

        from fullfinity.engine.base import company_today

        customer = await self._contact("inv_day_cust")
        variant = await self._service_product()
        if not variant:
            self.skipTest("no product variant available")
        company = await get_model("Company").filter().first()
        ticket = await self._ticket(contact=customer, company=company)
        await ticket.update(service_product=variant, rate_per_hour=120.0)
        await self._log(ticket, 1.5, billable=True)

        with self.move_clock(days=3):
            invoice = await ticket._create_invoice()
            today = await company_today(company.id)
        self.assertNotEqual(today, date.today())
        self.assertEqual(invoice.date, today)


class TestCreateInvoiceButton(SaleBase):
    """The button OPENS the invoice it drafted. It used to return the invoice record, which
    the screen cannot act on: the agent was left on the ticket with no sign of an invoice."""

    async def test_button_opens_the_invoice(self):
        customer = await self._contact("inv_button")
        variant = await TestInvoicing._service_product(self)
        if not variant:
            self.skipTest("no product variant available")
        company = await get_model("Company").filter().first()
        if not await get_model("Journal").filter(type="Sale", company=company).first():
            self.skipTest("no sales journal configured in test DB")
        if not await get_model("Account").filter(type="Income", companies__in=[company]).first():
            self.skipTest("no income account configured in test DB")

        ticket = await self._ticket(contact=customer, company=company)
        await ticket.update(service_product=variant, rate_per_hour=90.0)
        await self._log(ticket, 1.5, billable=True)

        action = await ticket.action_create_invoice()
        self.assertEqual(action["model"], "FinancialDocument")
        invoice = await get_model("FinancialDocument").filter(id=action["record_id"]).first()
        self.assertIsNotNone(invoice)
        self.assertEqual(invoice.reference, ticket.name)

    async def test_hours_to_invoice_counts_only_unbilled_time(self):
        """Create Invoice shows on Hours to Invoice, not Billable Hours: once the time is on an
        invoice the button goes, instead of staying to answer every click with an error."""
        customer = await self._contact("inv_left")
        variant = await TestInvoicing._service_product(self)
        if not variant:
            self.skipTest("no product variant available")
        company = await get_model("Company").filter().first()
        if not await get_model("Journal").filter(type="Sale", company=company).first():
            self.skipTest("no sales journal configured in test DB")
        if not await get_model("Account").filter(type="Income", companies__in=[company]).first():
            self.skipTest("no income account configured in test DB")

        ticket = await self._ticket(contact=customer, company=company)
        await ticket.update(service_product=variant, rate_per_hour=90.0)
        await self._log(ticket, 2.0, billable=True)
        await self._log(ticket, 1.0, billable=False)
        Ticket = get_model("HelpdeskTicket")
        ticket = await Ticket.filter(id=ticket.id).first()
        self.assertEqual(ticket.hours_to_invoice, 2.0)

        await ticket._create_invoice()
        ticket = await Ticket.filter(id=ticket.id).first()
        self.assertEqual(ticket.hours_to_invoice, 0.0)
        self.assertEqual(ticket.billable_hours, 2.0)


class TestShippedSupportProduct(SaleBase):
    """The product the whole billing flow resolves to has to actually be there.

    It is shipped in data/ precisely so a fresh install can invoice without configuring
    anything, which makes its absence invisible until someone presses Create Invoice — or
    opens the Support Product picker and finds it empty.
    """

    async def test_the_support_product_is_seeded_with_a_sellable_variant(self):
        product = await get_model("Product").filter(identifier="helpdesk_service_product").first()
        self.assertIsNotNone(product, "the Support Services product is not seeded")

        variant = await get_model("ProductVariant").filter(product=product.id).first()
        self.assertIsNotNone(variant, "the Support Services product has no variant to bill against")
        # The Support Product picker lists sellable variants — a variant outside that filter
        # is a product nobody can choose and the setting's stated default is a lie.
        self.assertTrue(
            variant.sale_allowed,
            "the shipped support product is not sellable, so it cannot appear in the picker",
        )

    async def test_the_setting_resolves_to_it_with_nothing_stored(self):
        """The setting is a resolver: unset, it answers with the shipped product.

        This is the seam the consumption site deliberately does NOT duplicate — the ticket
        asks the setting and trusts the answer — so if the resolver stops resolving, nothing
        else is looking.
        """
        resolved = await get_model("Configuration").get_config("helpdesk_service_product")
        self.assertIsNotNone(resolved, "the unset Support Product setting resolved to nothing")

        product = await get_model("Product").filter(identifier="helpdesk_service_product").first()
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        self.assertEqual(resolved, variant.id)

    async def test_the_picker_filter_finds_it(self):
        # The exact expression the Support Product setting declares.
        variants = await get_model("ProductVariant").filter(Q(sale_allowed=True)).all()
        product = await get_model("Product").filter(identifier="helpdesk_service_product").first()
        self.assertIsNotNone(product, "the Support Services product is not seeded")
        self.assertIn(
            product.id, {v.product_id for v in variants},
            "the shipped support product does not match the picker's own filter",
        )


class TestBillingResolves(SaleBase):
    """Nothing has to be configured on a ticket before it can be invoiced.

    The button used to refuse until an agent had set BOTH a service product and a rate on the
    ticket, so the normal case — log time, press the button — was an error message about
    configuration. Both are overrides now, and a blank one resolves.
    """

    async def _price_the_support_product(self, price):
        """Price the shipped support product, the way a business does once at setup."""
        product = await get_model("Product").filter(identifier="helpdesk_service_product").first()
        if not product:
            self.skipTest("the Support Services product is not seeded in this database")
        await product.update(sale_price=price)
        return product

    async def test_invoicing_needs_nothing_set_on_the_ticket(self):
        # Priced ONCE at setup; every ticket after that invoices with nothing filled in on it.
        await self._price_the_support_product(90.0)
        contact = await self._contact("resolves")
        ticket = await self._ticket(contact=contact)
        await self._log(ticket, 2.0)
        self.assertFalse(ticket.service_product_id)
        self.assertFalse(ticket.rate_per_hour)

        await ticket._create_invoice()

        line = await get_model("FinancialDocumentLine").filter(
            description=f"Support — {ticket.name}"
        ).first()
        self.assertIsNotNone(line, "invoicing a ticket with no billing set up produced nothing")
        self.assertIsNotNone(line.product_id, "the line was raised against no product")
        self.assertEqual(float(line.unit_price), 90.0)

    async def test_an_unpriced_service_is_the_one_thing_it_cannot_invent(self):
        """What an hour of support costs is a business decision, not a derivable fact.

        So this one refusal stays — but it points at Setup, where the answer is given ONCE,
        rather than at the ticket, where it used to demand the same answer every time.
        """
        await self._price_the_support_product(0.0)
        contact = await self._contact("unpriced")
        ticket = await self._ticket(contact=contact)
        await self._log(ticket, 1.0)

        with self.assertRaises(UserError) as caught:
            await ticket._create_invoice()
        message = str(caught.exception)
        self.assertIn("Setup", message)
        self.assertNotIn("on the ticket before invoicing", message)

    async def test_the_ticket_still_overrides_what_it_names(self):
        # Resolution is a fallback, never a substitution: a rate typed on the ticket wins.
        contact = await self._contact("override")
        ticket = await self._ticket(contact=contact, rate_per_hour=123.0)
        await self._log(ticket, 1.0)

        await ticket._create_invoice()

        line = await get_model("FinancialDocumentLine").filter(
            description=f"Support — {ticket.name}"
        ).first()
        self.assertEqual(float(line.unit_price), 123.0)

    async def test_a_customers_only_contract_is_linked_for_them(self):
        # A contract belongs to a customer and the ticket knows who that is; asking an agent
        # to look it up on every ticket is asking them to retype a derivable fact.
        contact = await self._contact("contracted")
        contract = (await get_model("HelpdeskContract").create(
            name=f"Pack-{uuid.uuid4().hex[:5]}", contact=contact, hours_purchased=10
        ))[0]

        ticket = await self._ticket(contact=contact)
        fresh = await get_model("HelpdeskTicket").filter(id=ticket.id).first()
        self.assertEqual(fresh.contract_id, contract.id)

    async def test_two_live_contracts_are_left_for_a_human(self):
        # Which pack the hours come out of is a real choice; guessing draws down the wrong one.
        contact = await self._contact("ambiguous")
        Contract = get_model("HelpdeskContract")
        for _ in range(2):
            await Contract.create(
                name=f"Pack-{uuid.uuid4().hex[:5]}", contact=contact, hours_purchased=5
            )

        ticket = await self._ticket(contact=contact)
        fresh = await get_model("HelpdeskTicket").filter(id=ticket.id).first()
        self.assertIsNone(fresh.contract_id)

    async def test_a_contract_named_by_the_caller_is_never_replaced(self):
        contact = await self._contact("explicit")
        Contract = get_model("HelpdeskContract")
        chosen = (await Contract.create(
            name=f"Chosen-{uuid.uuid4().hex[:5]}", contact=contact, hours_purchased=5
        ))[0]
        await Contract.create(
            name=f"Other-{uuid.uuid4().hex[:5]}", contact=contact, hours_purchased=5
        )

        ticket = await self._ticket(contact=contact, contract=chosen)
        fresh = await get_model("HelpdeskTicket").filter(id=ticket.id).first()
        self.assertEqual(fresh.contract_id, chosen.id)


class TestTicketFollowFieldsComposition(SaleBase):
    async def test_follow_fields_survive_ticket_inherit_fragment(self):
        """Regression guard for compose-time `_follow_fields` merging: helpdesk_sale ships a
        HelpdeskTicket `__inherit__` fragment (the timesheets O2M). That fragment declares
        no follow fields and sits ahead of the base in the composed MRO — without an explicit
        union at composition its empty list would shadow the base's, silently disabling the
        assignee/customer auto-follow."""
        Ticket = get_model("HelpdeskTicket")
        self.assertIn("assigned_user", Ticket._follow_fields)
        self.assertIn("contact", Ticket._follow_fields)


class TestTicketTimeIsNamed(TestCase):
    """The shared approval queue names ticket time, as it names task time."""

    async def test_ticket_time_is_named_by_subject_and_customer(self):
        customer = (await get_model("Contact").create(name="Label Customer"))[0]
        team = (await get_model("HelpdeskTeam").create(name="Label Team"))[0]
        ticket = (await get_model("HelpdeskTicket").create(
            name="Label Ticket", contact=customer.id, team=team.id))[0]
        logged = (await get_model("Timesheet").create(ticket=ticket.id, hours=1.0, description="x"))[0]
        row = await get_model("Timesheet").filter(id=logged.id).get()
        self.assertEqual(row.work, "Label Ticket — Label Customer")
