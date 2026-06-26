"""Billable support — the helpdesk_sale bridge.

Logs time against tickets, draws that time down against a prepaid support contract, and
turns billable, un-invoiced time into a customer invoice. Mirrors the project_invoicing
pattern (FinancialDocument + lines, Sale journal, income account) rather than coupling to
projects — a ticket is the unit of work here, not a task.
"""

from datetime import date

from fullfinity.engine.base import *


class HelpdeskContract(Model):
    """A prepaid support contract / hours pack for a customer. Tickets linked to it draw
    down the purchased hours; `hours_remaining` is computed live from logged time."""

    _verbose_name = "Support Contract"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    contact = ManyToOne(
        "Contact",
        related_name="support_contracts",
        required=True,
        on_delete="RESTRICT",
        description="Customer",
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
                rows = await get_model("HelpdeskTimesheet").filter(
                    Q(ticket__contract__id__eq=record.id) & Q(is_billable=True)
                ).all()
                used = sum(r.hours or 0.0 for r in rows)
            record.hours_used = used
            record.hours_remaining = (record.hours_purchased or 0.0) - used


class HelpdeskTimesheet(Model):
    """A unit of time logged by an agent against a ticket — the source of truth for
    billable support effort."""

    _verbose_name = "Support Timesheet"
    _order_by = ["date DESC", "id DESC"]
    _track = True

    ticket = ManyToOne(
        "HelpdeskTicket",
        related_name="timesheets",
        required=True,
        on_delete="CASCADE",
        description="Ticket",
    )
    user = ManyToOne(
        "User",
        related_name="helpdesk_timesheets",
        default=lambda self: get_current_user(self),
        on_delete="SET NULL",
        description="Agent",
    )
    date = Date(required=True, default=lambda self: date.today(), description="Date")
    hours = Float(default=0.0, required=True, description="Hours")
    description = Char(max_length=255, description="Description")
    is_billable = Boolean(default=True, description="Billable")
    invoice_line = ManyToOne(
        "FinancialDocumentLine",
        related_name="helpdesk_timesheets",
        on_delete="SET NULL",
        description="Invoice Line",
        hint="Set once this time has been invoiced.",
    )
    invoiced = Boolean(default=False, calculate="compute_invoiced", store=True, description="Invoiced")

    @Model.calculate("invoice_line")
    async def compute_invoiced(self):
        for record in self:
            record.invoiced = bool(record.invoice_line_id)

    @Model.validate("hours")
    def validate_hours(self):
        if self.hours is not None and self.hours < 0:
            raise ValidationError("Logged hours cannot be negative.")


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
    )
    rate_per_hour = Float(default=0.0, description="Rate / Hour")

    billable_hours = Float(calculate="compute_billable_hours", store=True, description="Billable Hours")

    @Model.calculate("timesheets", "timesheets__hours", "timesheets__is_billable")
    async def compute_billable_hours(self):
        for record in self:
            total = 0.0
            if record.id:
                await record.fetch_related("timesheets")
                total = sum((t.hours or 0.0) for t in (record.timesheets or []) if t.is_billable)
            record.billable_hours = total

    async def action_create_invoice(self):
        """Turn this ticket's billable, un-invoiced time into a customer invoice — one
        line, quantity = billable hours, at the ticket's rate."""
        if not self.rate_per_hour or self.rate_per_hour <= 0:
            raise UserError("Set a Rate / Hour on the ticket before invoicing.")
        if not self.service_product_id:
            raise UserError("Set a Service Product on the ticket before invoicing.")

        await self.fetch_related("company", "contact", "service_product")
        company = self.company
        if not company:
            raise UserError("This ticket has no company to invoice from.")

        Timesheet = get_model("HelpdeskTimesheet")
        rows = await Timesheet.filter(
            Q(ticket__id__eq=self.id) & Q(is_billable=True) & Q(invoice_line__isnull=True)
        ).all()
        billable = [t for t in rows if (t.hours or 0) > 0]
        if not billable:
            raise UserError("No billable, un-invoiced time on this ticket.")

        Journal = get_model("Journal")
        journal = await Journal.filter(type="Sale", company=company).first()
        if not journal:
            raise UserError("No sales journal configured for this company.")

        await company.fetch_related("currency")
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        invoice = (await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.contact,
            company=company,
            currency=company.currency,
            journal=journal,
            date=date.today(),
            due_date=date.today(),
            reference=self.name,
        ))[0]

        account = await self._helpdesk_income_account(company)
        total_hours = sum(t.hours or 0.0 for t in billable)
        inv_line = (await FinancialDocumentLine.create(
            financial_document=invoice,
            product=self.service_product,
            description=f"Support — {self.name}",
            quantity=total_hours,
            unit_price=self.rate_per_hour,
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

        Account = get_model("Account")
        account = await Account.filter(type="Income", companies__in=[company]).first()
        if not account:
            raise UserError("No income account configured. Set one up in the Invoicing module.")
        return account
