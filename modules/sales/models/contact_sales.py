# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ContactSales(Model):
    """Extension of Contact to add sales-specific fields."""

    __inherit__ = "Contact"

    # === Default Pricelist ===
    pricelist = ManyToOne(
        "Pricelist",
        related_name="customers",
        description="Pricelist",
        on_delete="SET NULL",
        hint="Default pricelist for this customer",
    )

    # === Account Ownership ===
    # A customer belongs to a rep, independently of who happens to key an order. Without
    # this the order's Salesperson could only ever record who typed it: it defaults to the
    # current user, and nothing else ever set it — so a storefront order named the shopper
    # as its own salesperson, and any commission or "my accounts" figure counted typists.
    # NOT named `user`: that is already the contact's linked login account (the reverse of
    # User.contact), and redeclaring it here would silently replace the relation the portal
    # sign-in flow depends on.
    salesperson = ManyToOne(
        "User",
        related_name="owned_contacts",
        description="Salesperson",
        on_delete="SET NULL",
        hint="Rep who owns this account. New orders for this customer default to them.",
        filter="Q(groups__identifier='core_internal')",
    )

    # === Sales Statistics ===
    sale_order_count = Integer(
        description="Orders Count",
        aggregate=Count("sale_orders", filter=Q(state__in=["Confirmed", "Done"])),
        store=False,
    )

    total_sales = Monetary(
        description="Total Sales",
        aggregate=Sum("sale_orders__total", filter=Q(state__in=["Confirmed", "Done"])),
        store=False,
        currency_field="active_currency",
    )

    # `active_currency` is NOT re-declared here — invoicing (a dependency) already defines
    # it as the acting company's currency. Re-declaring it overwrote that definition with a
    # `company__currency` path that is null on a shared contact, so every rollup amount on
    # the contact lost its symbol.

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    # =========================================================================
    # ACTIONS
    # =========================================================================

    @Model.method
    async def action_view_sale_orders(cls, records):
        """The customer's actual orders — the list behind the Orders button.

        Scoped to the same states `compute_sale_statistics` counts. Opening every order
        regardless of state would show quotes and cancellations the button's own number
        excludes, so the count and the list it opens would disagree.
        """
        record = records[0]

        # One order opens AS that order — a count that reads "1" should not hand back a
        # one-row list to click through. Costs a read the filter alone would not do, on a
        # click rather than a page render, and only to answer "is there exactly one".
        SaleOrder = get_model("SaleOrder")
        order_ids = await SaleOrder.filter(
            contact=record.id, state__in=["Confirmed", "Done"]
        ).values_list("id", flat=True).all()
        if len(order_ids) == 1:
            return await get_action(model="SaleOrder", record_id=order_ids[0])

        return await get_action(
            identifier="sale_order_action",
            global_filter=f"Q(contact__eq={record.id}) & Q(state__in=['Confirmed','Done'])",
        )

    async def get_customer_pricelist(self):
        """Effective customer pricelist, resolved commercial-entity first.

        Prefers the related company's (parent's) pricelist when this contact belongs
        to one; otherwise this contact's own. Returns None when neither is set, so the
        caller can fall back to a storefront/company default.

        A contact is normally SHARED (no company of its own), and a shared record may
        reference anything — so nothing stops one holding a pricelist private to another
        company. Selling to that customer from a second entity must not silently price
        against a list that entity cannot even read, so a pricelist belonging to someone
        else's company is skipped here and the caller's own default applies instead.
        """
        await self.fetch_related("parent", "pricelist")
        if self.parent:
            await self.parent.fetch_related("pricelist")
            if self._usable_pricelist(self.parent.pricelist):
                return self.parent.pricelist
        if self._usable_pricelist(self.pricelist):
            return self.pricelist
        return None

    def _usable_pricelist(self, pricelist):
        """True when `pricelist` may price an order for the company being acted for.

        Blank `company` means shared — every company may use it. Otherwise it has to be
        the acting company's own.
        """
        if not pricelist:
            return False
        env = env_ctx.get()
        return not pricelist.company_id or pricelist.company_id == env.company_id

    async def get_customer_salesperson_id(self):
        """Id of the rep who owns this account, resolved commercial-entity first.

        Mirrors `get_customer_pricelist`: a person at a company is served by the rep who
        owns the company, unless that person has been given their own. Returns None when
        neither carries one, so the caller keeps whatever default it already had.

        Deliberately returns an id rather than a record — the storefront resolves this
        while acting as the shopper, who has no read access to User.
        """
        await self.fetch_related("parent")
        if self.parent and self.parent.salesperson_id:
            return self.parent.salesperson_id
        return self.salesperson_id

    async def get_customer_salesperson(self):
        """`get_customer_salesperson_id` as a record, for callers that need one.

        Only safe where the caller may read User — an internal user on the order form or
        the quote action, never the storefront.
        """
        user_id = await self.get_customer_salesperson_id()
        if not user_id:
            return None
        User = get_model("User")
        return await User.filter(id=user_id).first()

    @Model.method
    async def action_create_quote(cls, records):
        """Create a new quote for this customer."""
        record = records[0]

        SaleOrder = get_model("SaleOrder")

        # Pricelist, payment terms and tax rule follow the customer on the order itself.
        vals = {
            "state": "Quote",
            "contact": record.id,
        }

        # The account's owner sells to them; only fall through to `user`'s
        # current-user default when nobody owns the account.
        salesperson_id = await record.get_customer_salesperson_id()
        if salesperson_id:
            vals["user"] = salesperson_id

        order = await SaleOrder.create(**vals)

        # Return action to view the created quote
        return await get_action(
            model="SaleOrder",
            record_id=order[0].id,
        )
