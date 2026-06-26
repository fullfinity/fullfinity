"""Billable support — timesheet rollup, contract draw-down, and billable→invoice.

The invoice path is exercised end-to-end (it really creates a FinancialDocument + line and
marks the time invoiced), since 'turns time into an invoice' is the whole point.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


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
        return (await get_model("HelpdeskTimesheet").create(
            ticket=ticket, hours=hours, is_billable=billable, description="work"
        ))[0]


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

        invoice = await ticket.action_create_invoice()
        self.assertIsNotNone(invoice)
        self.assertEqual(invoice.type, "Customer Invoice")

        Line = get_model("FinancialDocumentLine")
        lines = await Line.filter(financial_document=invoice.id).all()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].quantity, 3.0)

        # The billed time is now linked to the invoice line.
        billed = await get_model("HelpdeskTimesheet").filter(ticket=ticket.id, invoice_line__isnull=False).all()
        self.assertEqual(len(billed), 2)

        # Re-invoicing finds nothing left.
        with self.assertRaises(UserError):
            await ticket.action_create_invoice()
