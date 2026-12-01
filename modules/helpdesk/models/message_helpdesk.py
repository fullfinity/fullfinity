# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class MessageHelpdesk(Model):
    """One seam on the ticket message thread for both directions:
      • a *customer* public reply (portal box or inbound email) → notify the assignee +
        reopen if closed in the window;
      • an *agent* public reply → the agent follows the ticket and claims it when unassigned.

    Direction is told apart by the author: the customer is the ticket's contact, an agent is
    any other internal user. Internal Notes are ignored either way."""

    __inherit__ = "Message"

    async def create(cls, records):
        result = await super().create(records)
        for message in result:
            await message._helpdesk_on_customer_reply()
            await message._helpdesk_on_agent_reply()
        return result

    async def _ticket_for(self):
        if self.model != "HelpdeskTicket" or self.message_type != "Message":
            return None
        return await get_model("HelpdeskTicket").filter(id=self.document).first()

    async def _helpdesk_on_customer_reply(self):
        ticket = await self._ticket_for()
        if not ticket:
            return
        # A customer reply is authored by the ticket's customer contact — an agent's
        # outbound reply (different author) and system mails (no author) are not.
        if not self.author_id or self.author_id != ticket.contact_id:
            return
        await ticket.register_customer_reply(self)

    async def _helpdesk_on_agent_reply(self):
        ticket = await self._ticket_for()
        if not ticket:
            return
        # An agent reply is authored by a STAFF login other than the ticket's customer. Staff
        # is asked positively (the same predicate the Assigned To picker uses): a portal login
        # is a User too, and a colleague of the customer replying through the portal is
        # another customer — not someone to hand the ticket to.
        if not self.author_id or self.author_id == ticket.contact_id:
            return
        agent = await get_model("User").filter(
            Q(contact=self.author_id) & Q(groups__identifier="core_internal")
        ).first()
        if not agent:
            return
        await ticket.register_agent_reply(agent)
