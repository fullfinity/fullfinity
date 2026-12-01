# SPDX-License-Identifier: Apache-2.0
"""Who the composer is prefilled with when a quotation is sent.

A customer that is a company routinely carries no email of its own — the address belongs
to the person underneath it, which is what the "new customer" quotation wizard creates and
what an import or a converted lead usually leaves behind. Handing the composer that company
verbatim produced a recipient it could not send to: the badge showed the customer's name,
and Send answered "No email recipients found."

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k test_send_recipient_resolution
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestSendRecipientResolution(TestCase):
    async def _order(self, customer):
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(state="Quote", contact=customer.id)
        return order[0]

    async def test_company_customer_resolves_to_its_contact_person(self):
        Contact = get_model("Contact")
        company = await Contact.create(name="Sendable Corp", entity_type="Company", is_customer=True)
        person = await Contact.create(
            name="Buyer",
            entity_type="Person",
            parent=company[0].id,
            is_customer=True,
            email="buyer@example.com",
        )
        order = await self._order(company[0])

        result = await order.action_send()

        self.assertEqual(result["type"], "send_message")
        self.assertEqual(
            result["contacts"], [{"id": person[0].id, "name": "Buyer", "email": "buyer@example.com"}]
        )

    async def test_customer_with_its_own_email_is_used_directly(self):
        Contact = get_model("Contact")
        customer = await Contact.create(
            name="Direct Corp", entity_type="Company", is_customer=True, email="ap@example.com"
        )
        order = await self._order(customer[0])

        result = await order.action_send()

        self.assertEqual([c["email"] for c in result["contacts"]], ["ap@example.com"])

    async def test_nobody_reachable_prefills_nothing(self):
        """The composer still opens — its Additional Contacts field is the way out."""
        Contact = get_model("Contact")
        customer = await Contact.create(name="Silent Corp", entity_type="Company", is_customer=True)
        order = await self._order(customer[0])

        result = await order.action_send()

        self.assertEqual(result["contacts"], [])
