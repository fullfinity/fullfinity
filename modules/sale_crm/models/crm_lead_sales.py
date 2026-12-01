# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.exceptions import UserError


class CrmLeadSales(Model):
    """Extension of CrmLead to add sales order integration."""

    __inherit__ = "CrmLead"

    # === Sales Orders ===
    # Note: sale_orders OneToMany is automatically created by SaleOrderCrm.opportunity ManyToOne

    sale_order_count = Integer(
        description="Orders Count",
        aggregate=Count("sale_orders"),
        store=False,
    )

    sale_order_total = Monetary(
        description="Total Sales",
        aggregate=Sum("sale_orders__total", filter=Q(state__in=["Confirmed", "Done"])),
        store=False,
        currency_field="company_currency",
    )

    # Related field for currency
    company_currency = ManyToOne(
        "Currency",
        related_name="crm_leads_sales_currency",
        description="Currency",
        related_field="company__currency",
        store=False,
        on_delete="SET NULL",
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_create_quotation(self):
        """Create a quotation from this opportunity.

        When the opportunity has no linked customer yet (the "new customer" case,
        where the customer lives only in the free-text company_name/contact_name/…
        fields), open a wizard to create or pick the Contact first — prefilled from
        those fields — instead of failing on the quotation's required `contact`.
        """
        if self.type != "Opportunity":
            raise UserError("Can only create quotations from opportunities.")

        await self.fetch_related("contact")
        if not self.contact:
            return {
                "type": "wizard",
                "model": "QuotationCustomerWizard",
                "title": "New Customer",
                "ctx": {
                    "active_model": "CrmLead",
                    "active_id": self.id,
                    "active_ids": [self.id],
                },
            }

        return await self._create_quotation_order()

    async def _create_quotation_order(self):
        """Build the quotation for this opportunity (customer already resolved)."""
        SaleOrder = get_model("SaleOrder")

        await self.fetch_related("contact", "user", "team", "company")

        # Pricelist, payment terms and tax rule follow the customer on the order itself,
        # so a quote from an opportunity carries the same terms as one keyed by hand.
        order_vals = dict(
            state="Quote",
            contact=self.contact.id,
            opportunity=self.id,
        )
        # Only include optional FK fields when non-None (passing None overrides required defaults)
        if self.company:
            order_vals["company"] = self.company.id
        if self.user:
            order_vals["user"] = self.user.id
        if self.team:
            order_vals["team"] = self.team.id
        order = await SaleOrder.create(**order_vals)

        # Return action to view the created quotation
        return await get_action(
            model="SaleOrder",
            record_id=order[0].id,
        )

    async def action_view_sale_orders(self):
        """View this opportunity's quotations/orders (the count on the smart button).

        Targets the Quotes action, NOT the Orders action: `sale_order_count` counts
        every linked SaleOrder regardless of state, but `sale_order_action` hard-filters
        to Confirmed/Done — so freshly-created quotations (Quote/Sent) would show "no
        records" even while the button reads "2 Quotations". The Quotes action has no
        state filter, so it lists exactly what the count counts.
        """
        return await get_action(
            identifier="sale_quote_action",
            global_filter=f"Q(opportunity__eq={self.id})",
        )

    async def action_view_sale_order_total(self):
        """View the confirmed orders behind the Total Sales figure.

        `sale_order_total` sums only Confirmed/Done orders, so it drills to the Orders
        action — whose own filter is exactly those two states — while the count beside
        it drills to Quotes. Pointing both stat buttons at the same unfiltered list left
        the money figure landing on a page of draft quotations that does not add up to
        it, and gave no way at all to reach the orders it was totalling.
        """
        return await get_action(
            identifier="sale_order_action",
            global_filter=f"Q(opportunity__eq={self.id})",
        )
