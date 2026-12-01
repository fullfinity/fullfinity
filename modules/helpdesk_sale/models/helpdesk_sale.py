# SPDX-License-Identifier: Apache-2.0
"""Billable support — the helpdesk_sale bridge.

Draws logged ticket time down against a prepaid support contract and turns billable,
un-invoiced time into a customer invoice. Time is logged on the shared `Timesheet`
(ticket link from base `helpdesk`, the billable flag/invoice line from
`timesheet_invoicing`); this module adds only the contract and the invoice flow — a
ticket is the unit of work here, not a task.
"""

from datetime import date

from fullfinity.engine.base import *


class HelpdeskContract(Model):
    """A prepaid support contract / hours pack for a customer. Tickets linked to it draw
    down the purchased hours; `hours_remaining` is computed live from logged time."""

    _verbose_name = "Support Contract"
    _order_by = ["name ASC"]
    _track = True
    _collaborate = True
    _follow_fields = ["contact"]

    name = Char(max_length=255, required=True, description="Name")
    contact = ManyToOne(
        "Contact",
        related_name="support_contracts",
        required=True,
        on_delete="RESTRICT",
        description="Customer",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
        searchable=True,
    )
    company = ManyToOne(
        "Company",
        related_name="support_contracts",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )
    hours_purchased = Float(default=0.0, description="Hours Purchased")
    active = Boolean(default=True, description="Active")

    hours_used = Float(calculate="compute_usage", store=False, description="Hours Used")
    hours_remaining = Float(calculate="compute_usage", store=False, description="Hours Remaining")

    @Model.calculate()
    async def compute_usage(self):
        for record in self:
            used = 0.0
            if record.id:
                Timesheet = get_model("Timesheet")
                # Draw-down uses the shared billable seam: time that can't be billed must not
                # consume the customer's prepaid balance either.
                used = (
                    await Timesheet.filter(
                        Timesheet.billable_filter() & Q(ticket__contract__id__eq=record.id)
                    ).sum("hours")
                    or 0.0
                )
            record.hours_used = used
            record.hours_remaining = record.hours_purchased - used


class HelpdeskTicketBilling(Model):
    """Billing extension on the ticket: a service product + rate, a contract link, a
    rolled-up billable-hours total, and the invoice action."""

    __inherit__ = "HelpdeskTicket"

    contract = ManyToOne(
        "HelpdeskContract",
        related_name="tickets",
        on_delete="SET NULL",
        description="Support Contract",
    )
    service_product = ManyToOne(
        "ProductVariant",
        related_name="helpdesk_service_tickets",
        on_delete="SET NULL",
        description="Service Product",
        hint="The product invoiced for billable support time.",
        filter="Q(sale_allowed=True)",
    )
    # The company's currency, because that is what the invoice this rate produces is raised
    # in (`action_create_invoice` builds it with `currency=company.currency`). Derived rather
    # than stored per ticket: a support rate is not a per-ticket currency decision.
    currency = ManyToOne(
        "Currency",
        related_name="helpdesk_tickets",
        related_field="company__currency",
        on_delete="SET NULL",
        description="Currency",
    )
    # Monetary, not Float. It is a price — it becomes the unit price of an invoice line — and
    # as a bare float it rendered as a naked number with no symbol and no currency rounding,
    # so an agent typing 85 could not tell which 85 they were promising.
    rate_per_hour = Monetary(
        default=0.0,
        description="Rate / Hour",
        currency_field="currency",
        # Zero is "not overridden" (see `_resolve_rate`), and nothing on the screen said so: a
        # ticket reading $0.00 looked like free support.
        hint="Leave at 0 to charge the support product's sales price.",
    )

    billable_hours = Float(calculate="compute_billable_hours", store=True, description="Billable Hours")
    # What Create Invoice would actually bill: time that counts commercially (the shared
    # billable seam — with Timesheet Approval, approved time only) and is not on an invoice
    # yet. The button used to be gated on Billable Hours, which counts every billable entry
    # ever logged, so it stayed on a fully invoiced ticket and answered every click with
    # "No billable, un-invoiced time".
    hours_to_invoice = Float(
        calculate="compute_hours_to_invoice",
        store=False,
        description="Hours to Invoice",
        hint="Billable time on this ticket not invoiced yet — what Create Invoice bills.",
    )

    @Model.calculate()
    async def compute_hours_to_invoice(self):
        """One grouped query for the whole page."""
        records = [record for record in self]
        for record in records:
            record.hours_to_invoice = 0.0
        ids = [record.id for record in records if record.id]
        if not ids:
            return
        Timesheet = get_model("Timesheet")
        rows = await (
            Timesheet.filter(
                Timesheet.billable_filter() & Q(ticket__in=ids) & Q(invoice_line__isnull=True)
            )
            .order_by()
            .annotate(hours=Sum("hours"))
            .group_by("ticket__id")
            .all()
        )
        by_ticket = {row["ticket__id"]: row.get("hours") or 0.0 for row in rows}
        for record in records:
            record.hours_to_invoice = by_ticket.get(record.id, 0.0)

    @Model.calculate("timesheets", "timesheets__hours", "timesheets__is_billable")
    async def compute_billable_hours(self):
        for record in self:
            total = 0.0
            if record.id:
                total = sum(t.hours for t in (record.timesheets or []) if t.is_billable)
            record.billable_hours = total

    async def create(cls, records):
        result = await super().create(records)
        for ticket in result:
            await ticket._link_support_contract()
        return result

    async def _link_support_contract(self):
        """Attach the customer's live support contract, if they have exactly one.

        A contract belongs to a CUSTOMER, and the ticket already knows who that is — asking an
        agent to look it up and pick it on every ticket is asking them to retype something the
        record can derive. Only when it is unambiguous: several live contracts is a real
        choice, and guessing one would draw hours down against the wrong pack. `setdefault`
        semantics — a contract named by the caller is an answer, never overwritten.
        """
        if self.contract_id or not self.contact_id:
            return
        contracts = await get_model("HelpdeskContract").filter(
            contact=self.contact_id, active=True
        ).all()
        if len(contracts) == 1:
            await self.update(contract=contracts[0].id)

    async def _resolve_service_product(self):
        """The product a support invoice is billed against: the ticket's own, else whatever
        the company's Support Product setting answers with.

        There is no "else the shipped product" leg here on purpose — the setting is a
        resolver, so an unset one already answers with the shipped product. Repeating that
        fallback at the consumption site is how the two drift apart.
        """
        if self.service_product_id:
            await self.fetch_related("service_product")
            return self.service_product

        # get_config returns the ID for a ManyToOne, resolver included.
        variant_id = await get_model("Configuration").get_config(
            "helpdesk_service_product", company_id=self.company_id
        )
        if not variant_id:
            return None
        return await get_model("ProductVariant").filter(id=variant_id).first()

    async def _resolve_rate(self, product):
        """What an hour of support costs: the ticket's own rate, else the sales price of the
        product it is billed against.

        The product's price IS the rate — there is deliberately no separate rate setting to
        disagree with it. A rate on the ticket is an OVERRIDE for the one job that was priced
        differently; a ticket naming none is the normal case, not a misconfigured one.
        """
        if self.rate_per_hour and self.rate_per_hour > 0:
            return self.rate_per_hour
        if product is not None:
            return await product.get_sale_price()
        return 0.0

    async def action_create_invoice(self):
        """The Create Invoice button: bill the time, then open the invoice it made.

        It used to return the invoice RECORD, which a button cannot do anything with — the
        click drafted an invoice and left the agent on the ticket with no sign of it."""
        invoice = await self._create_invoice()
        return await get_action(model="FinancialDocument", record_id=invoice.id)

    async def _create_invoice(self):
        """Turn this ticket's billable, un-invoiced time into a customer invoice — one
        line, quantity = billable hours, at the ticket's rate.

        Nothing here has to be filled in first: the product and the rate RESOLVE (ticket ->
        company setting -> the shipped support product and its price). It used to refuse the
        button until an agent had set both on the ticket, which made the normal case — log
        time, press the button — an error message about configuration.
        """
        await self.fetch_related("company", "contact", "service_product")
        company = self.company
        if not company:
            raise UserError("This ticket has no company to invoice from.")

        product = await self._resolve_service_product()
        if product is None:
            raise UserError(
                "There is no product to bill support against. Set one under Setup, or restore "
                "the Support Services product."
            )
        rate = await self._resolve_rate(product)
        if not rate or rate <= 0:
            raise UserError(
                "Support time has no price. Give the support product a sales price under "
                "Setup, or a rate to this ticket."
            )

        Timesheet = get_model("Timesheet")
        rows = await Timesheet.filter(
            Timesheet.billable_filter() & Q(ticket__id__eq=self.id) & Q(invoice_line__isnull=True)
        ).all()
        billable = [t for t in rows if (t.hours) > 0]
        if not billable:
            raise UserError("No billable, un-invoiced time on this ticket.")

        Journal = get_model("Journal")
        journal = await Journal.resolve_default(company.id, "Sale")
        if not journal:
            raise UserError("No sales journal configured for this company.")

        await company.fetch_related("currency")
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        # The invoice is a system consequence of the (already-authorized) "Create
        # Invoice" ticket action. FinancialDocument/Line create is invoicing_admin-only
        # and a helpdesk agent isn't an invoicing admin, so mint the document as a
        # system op rather than granting helpdesk users invoice-create.
        with elevate():
            invoice = (await FinancialDocument.create(
                type="Customer Invoice",
                contact=self.contact,
                company=company,
                currency=company.currency,
                journal=journal,
                date=date.today(),
                # Terms and due date follow the customer (FinancialDocument
                # compute_payment_terms / compute_due_date) — "due today" overrode both.
                reference=self.name,
            ))[0]

            account = await self._helpdesk_income_account(company)
            total_hours = sum(t.hours for t in billable)
            inv_line = (await FinancialDocumentLine.create(
                financial_document=invoice,
                product=product,
                description=f"Support — {self.name}",
                quantity=total_hours,
                unit_price=rate,
                account=account,
                sequence=10,
            ))[0]
            for t in billable:
                await t.update(invoice_line=inv_line.id)

        return invoice

    async def _helpdesk_income_account(self, company):
        """Income account for support service lines — service product's category, else the
        company default, else any income account."""
        await self.fetch_related("service_product", "service_product__product", "service_product__product__category")
        variant = self.service_product
        if variant and variant.product and variant.product.category and variant.product.category.income_account_id:
            return variant.product.category.income_account

        # No category income account -> resolve the default_income role (mapping → chart).
        Account = get_model("Account")
        return await Account.resolve_role("default_income", company_id=company.id)
