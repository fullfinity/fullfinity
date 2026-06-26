from datetime import date

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.Q import Q


class ProjectBilling(Model):
    """Billing extension for Project: invoice billable timesheets to the customer."""

    __inherit__ = "Project"

    billable = Boolean(default=False, description="Billable", hint="Allow invoicing this project's timesheets")
    service_product = ManyToOne(
        "ProductVariant",
        related_name="billed_projects",
        on_delete="SET NULL",
        description="Service Product",
        hint="The service product invoice lines are created from",
    )
    timesheet_rate = Monetary(
        default=0.0,
        description="Rate / Hour",
        hint="Amount billed per logged hour",
    )
    timesheet_cost_rate = Monetary(
        default=0.0,
        description="Cost / Hour",
        hint="Internal cost per logged hour, used for profitability.",
    )

    # === Profitability (revenue vs cost) ===
    project_cost = Monetary(
        default=0.0,
        description="Cost",
        calculate="compute_profitability",
        store=False,
    )
    project_revenue = Monetary(
        default=0.0,
        description="Invoiced",
        calculate="compute_profitability",
        store=False,
    )
    project_margin = Monetary(
        default=0.0,
        description="Margin",
        calculate="compute_profitability",
        store=False,
    )
    project_margin_percent = Float(
        default=0.0,
        description="Margin %",
        calculate="compute_profitability",
        store=False,
    )

    @Model.calculate("tasks")
    async def compute_profitability(self):
        Timesheet = get_model("ProjectTimesheet")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        for record in self:
            if not record.id:
                record.project_cost = record.project_revenue = 0.0
                record.project_margin = record.project_margin_percent = 0.0
                continue

            timesheets = await Timesheet.filter(project__id__eq=record.id).all()
            hours = sum(t.hours or 0 for t in timesheets)
            record.project_cost = round(hours * (record.timesheet_cost_rate or 0.0), 2)

            # Revenue = the distinct invoice lines these timesheets were billed on
            # (one line aggregates many timesheets, so dedupe by line id).
            line_ids = {t.invoice_line_id for t in timesheets if t.invoice_line_id}
            revenue = 0.0
            if line_ids:
                lines = await FinancialDocumentLine.filter(id__in=list(line_ids)).all()
                revenue = sum(l.subtotal or 0.0 for l in lines)
            record.project_revenue = round(revenue, 2)

            record.project_margin = round(record.project_revenue - record.project_cost, 2)
            record.project_margin_percent = (
                round(record.project_margin / record.project_revenue * 100, 1) if record.project_revenue else 0.0
            )

    async def action_create_invoice(self):
        """Create a customer invoice from this project's billable, un-invoiced timesheets.

        One invoice line per task (aggregated hours x the project rate). Each
        timesheet is linked to its created line so it isn't billed twice.
        """
        await self.fetch_related("contact", "company", "company__currency", "service_product")

        if not self.contact:
            raise UserError("Set a customer (Contact) on the project before invoicing.")
        if not self.service_product:
            raise UserError("Set a Service Product on the project's Billing tab before invoicing.")
        rate = self.timesheet_rate or 0.0
        if rate <= 0:
            raise UserError("Set a Rate / Hour on the project's Billing tab before invoicing.")

        company = self.company
        if not company:
            raise UserError("Set a company on the project before invoicing.")

        Timesheet = get_model("ProjectTimesheet")
        timesheets = (
            await Timesheet.filter(Q(project__id__eq=self.id) & Q(is_billable=True) & Q(invoice_line__isnull=True))
            .prefetch_related("task")
            .all()
        )
        billable = [t for t in (timesheets or []) if (t.hours or 0) > 0]
        if not billable:
            raise UserError("No billable, un-invoiced time on this project.")

        Journal = get_model("Journal")
        journal = await Journal.filter(type="Sale", company=company).first()
        if not journal:
            raise UserError("No sales journal configured for this company.")

        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.contact,
            company=company,
            currency=company.currency,
            journal=journal,
            date=date.today(),
            due_date=date.today(),
            reference=self.name,
        )

        account = await self._get_project_income_account(company)

        # Aggregate billable hours per task -> one invoice line each.
        by_task = {}
        for t in billable:
            bucket = by_task.setdefault(
                t.task_id, {"hours": 0.0, "task_name": t.task.name if t.task else "", "lines": []}
            )
            bucket["hours"] += t.hours or 0.0
            bucket["lines"].append(t)

        seq = 10
        for bucket in by_task.values():
            inv_line = await FinancialDocumentLine.create(
                financial_document=invoice,
                product=self.service_product,
                description=f"{self.name} — {bucket['task_name']}",
                quantity=bucket["hours"],
                unit_price=rate,
                account=account,
                sequence=seq,
            )
            seq += 10
            for t in bucket["lines"]:
                await t.update(invoice_line=inv_line.id)

        return await get_action(model="FinancialDocument", record_id=invoice.id)

    async def _get_project_income_account(self, company):
        """Income account for project service lines — service product category,
        else the company default, else any income account."""
        await self.fetch_related("service_product", "service_product__product", "service_product__product__category")
        variant = self.service_product
        if variant and variant.product and variant.product.category:
            category = variant.product.category
            if category.income_account:
                return category.income_account

        Configuration = get_model("Configuration")
        account_id = await Configuration.get_config("default_income_account", company.id)
        Account = get_model("Account")
        if account_id:
            account = await Account.filter(id=account_id).first()
            if account:
                return account

        account = await Account.filter(type="Income", companies__in=[company]).first()
        if not account:
            raise UserError("No income account configured. Set one up in the Invoicing module.")
        return account


class ProjectTimesheetBilling(Model):
    """Billing extension for ProjectTimesheet: billable flag + invoice link."""

    __inherit__ = "ProjectTimesheet"

    is_billable = Boolean(default=True, description="Billable")
    invoice_line = ManyToOne(
        "FinancialDocumentLine",
        related_name="project_timesheets",
        on_delete="SET NULL",
        description="Invoice Line",
        hint="Set once this timesheet has been invoiced",
    )
    invoiced = Boolean(
        default=False,
        calculate="compute_invoiced",
        store=True,
        description="Invoiced",
    )

    @Model.calculate("invoice_line")
    async def compute_invoiced(self):
        for record in self:
            record.invoiced = bool(record.invoice_line_id)
