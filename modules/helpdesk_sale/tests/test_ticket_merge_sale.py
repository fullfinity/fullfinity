# SPDX-License-Identifier: Apache-2.0
"""Merging tickets moves their un-invoiced time; invoiced time and contracts are respected."""

import uuid

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase


class TestTicketMergeTime(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        Team = get_model("HelpdeskTeam")
        cls.team = await Team.filter(name="Support").first() or (await Team.create(name="Support"))[0]

    async def _customer(self):
        return (
            await get_model("Contact").create(
                name=f"Time Customer {uuid.uuid4().hex[:6]}",
                email=f"{uuid.uuid4().hex[:8]}@merge.test",
                is_customer=True,
            )
        )[0]

    async def _ticket(self, **vals):
        vals.setdefault("name", "Server down")
        vals.setdefault("team", self.team)
        return (await get_model("HelpdeskTicket").create(**vals))[0]

    async def _log(self, ticket, hours):
        Timesheet = get_model("Timesheet")
        entry = (await Timesheet.create(ticket=ticket, hours=hours, is_billable=True, description="work"))[0]
        # Approve-before-bill when timesheet approval is co-installed (see test_helpdesk_sale).
        if "approval_state" in Timesheet._fields:
            await entry.update(approval_state="Approved")
        return entry

    async def test_uninvoiced_time_moves_to_the_target(self):
        customer = await self._customer()
        target = await self._ticket(contact=customer)
        dup = await self._ticket(contact=customer)
        await self._log(target, 1.0)
        entry = await self._log(dup, 2.5)

        await target.merge_tickets([dup])

        entry = await get_model("Timesheet").filter(id=entry.id).first()
        self.assertEqual(entry.ticket_id, target.id)
        target = await get_model("HelpdeskTicket").filter(id=target.id).first()
        self.assertEqual(target.billable_hours, 3.5)

    async def test_invoiced_time_stays_on_its_ticket(self):
        company = await get_model("Company").filter().first()
        if not await get_model("Journal").filter(type="Sale", company=company).first():
            self.skipTest("no sales journal configured in test DB")
        variant = await get_model("ProductVariant").filter().first()
        if not variant:
            self.skipTest("no product variant available")
        customer = await self._customer()
        target = await self._ticket(contact=customer, company=company)
        dup = await self._ticket(contact=customer, company=company)
        await dup.update(service_product=variant, rate_per_hour=90.0)
        billed = await self._log(dup, 2.0)
        await dup._create_invoice()
        open_entry = await self._log(dup, 1.0)

        await target.merge_tickets([dup])

        Timesheet = get_model("Timesheet")
        self.assertEqual((await Timesheet.filter(id=billed.id).first()).ticket_id, dup.id)
        self.assertEqual((await Timesheet.filter(id=open_entry.id).first()).ticket_id, target.id)
        # The target adopts the billing terms it had none of.
        target = await get_model("HelpdeskTicket").filter(id=target.id).first()
        self.assertEqual(target.service_product_id, variant.id)
        self.assertEqual(target.rate_per_hour, 90.0)

    async def test_target_adopts_the_contract(self):
        customer = await self._customer()
        contract = (
            await get_model("HelpdeskContract").create(name="Pack", contact=customer, hours_purchased=10)
        )[0]
        target = await self._ticket(contact=customer)
        await target.update(contract=None)
        dup = await self._ticket(contact=customer, contract=contract)
        await target.merge_tickets([dup])
        target = await get_model("HelpdeskTicket").filter(id=target.id).first()
        self.assertEqual(target.contract_id, contract.id)

    async def test_different_contracts_are_refused(self):
        customer = await self._customer()
        Contract = get_model("HelpdeskContract")
        one = (await Contract.create(name="Pack A", contact=customer, hours_purchased=5))[0]
        two = (await Contract.create(name="Pack B", contact=customer, hours_purchased=5))[0]
        target = await self._ticket(contact=customer, contract=one)
        dup = await self._ticket(contact=customer, contract=two)
        with self.assertRaises(UserError):
            await target.merge_tickets([dup])
        self.assertTrue((await get_model("HelpdeskTicket").filter(id=dup.id).first()).active)
