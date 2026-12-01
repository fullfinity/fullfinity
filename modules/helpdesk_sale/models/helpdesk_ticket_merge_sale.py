# SPDX-License-Identifier: Apache-2.0
"""What merging tickets means for billable support: the logged time follows the request."""

from fullfinity.engine.base import *


class HelpdeskTicketMergeSale(Model):
    __inherit__ = "HelpdeskTicket"

    async def _merge_check(self, others):
        """Two different support contracts are refused: moving the time would draw one
        contract's hours down against the other's pack."""
        await super()._merge_check(others)
        contracts = {ticket.contract_id for ticket in [self, *others] if ticket.contract_id}
        if len(contracts) > 1:
            raise UserError(
                t("These tickets draw on different support contracts. Merging them would move logged time from one contract to the other, so only tickets on the same contract (or none) can be merged.")
            )

    async def _merge_values(self, others):
        """The surviving ticket adopts a contract, service product and rate it has none of."""
        vals = await super()._merge_values(others)
        if not self.contract_id:
            contract = next((o.contract_id for o in others if o.contract_id), None)
            if contract:
                vals["contract"] = contract
        if not self.service_product_id:
            product = next((o.service_product_id for o in others if o.service_product_id), None)
            if product:
                vals["service_product"] = product
        if not self.rate_per_hour:
            rate = next((o.rate_per_hour for o in others if o.rate_per_hour), None)
            if rate:
                vals["rate_per_hour"] = rate
        return vals

    async def _merge_transfer(self, others):
        """Un-invoiced time moves, so Create Invoice on the surviving ticket bills all of it.

        Invoiced time stays where it is: it is a billed financial fact, frozen against edits,
        and the invoice it is on was raised for THAT ticket — re-homing it would leave the
        invoice line describing a ticket the time no longer belongs to."""
        await super()._merge_transfer(others)
        await get_model("Timesheet").filter(
            Q(ticket__in=[other.id for other in others]) & Q(invoice_line__isnull=True)
        ).update(ticket=self.id)
