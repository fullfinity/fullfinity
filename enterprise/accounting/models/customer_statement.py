# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.modules.invoicing.models._ledger import check_books, open_items_as_of
from fullfinity.engine.utils import money_is_zero


class CustomerStatementData(Model):
    """
    Transient model for the enterprise Customer Statements client action.
    Provides customer list with balances and delegates to the free
    CustomerStatementWizard for per-customer statement data.
    """

    _verbose_name = "Customer Statement Data"
    _transient = True

    statement_date = Date(
        description="Statement Date",
        default=lambda self: company_today(),
    )
    company = ManyToOne(
        "Company",
        related_name="customer_statement_data_records",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )
    contact = ManyToOne(
        "Contact",
        related_name="customer_statement_data_records",
        description="Customer",
        on_delete="SET NULL",
    )
    overdue_only = Boolean(
        description="Overdue Only",
        default=False,
    )

    @Model.client_callable
    async def action_get_customers(self):
        """Customers with an open receivable balance at the end of the statement date,
        largest first.

        A customer's total due is their open residuals SIGNED — an unapplied payment or
        credit lowers it (it used to add each residual's absolute value, so a payment not
        yet matched raised what the customer was told they owed). The residuals are those
        of the statement date, not today's (`open_items_as_of`): a past statement date lists
        the customers who owed money THEN. Overdue counts only open amounts past their due
        date on the statement date. Read through the ORM for the statement's company.
        """
        await self.fetch_related("company", "company__currency")
        await check_books(self.company)
        company_id = self.company.id
        as_of = self.statement_date or await company_today(company_id)

        with as_company(company_id):
            items = await open_items_as_of(company_id, as_of, "Receivable")
        by_contact = {}
        for line, residual in items:
            due = line.due_date or line.entry.date
            data = by_contact.setdefault(line.contact_id, {"total_due": 0.0, "overdue_amount": 0.0, "oldest": None})
            data["total_due"] += residual
            if residual > 0:
                if due < as_of:
                    data["overdue_amount"] += residual
                data["oldest"] = due if data["oldest"] is None else min(data["oldest"], due)

        with elevate():
            contacts = {
                c.id: c
                for c in await get_model("Contact").filter(id__in=list(by_contact)).include_archived().all()
            }
        customers = []
        for contact_id, data in by_contact.items():
            if money_is_zero(data["total_due"], self.company.currency):
                continue
            overdue = max(0.0, min(data["overdue_amount"], data["total_due"]))
            if self.overdue_only and overdue <= 0:
                continue
            contact = contacts.get(contact_id)
            customers.append(
                {
                    "id": contact_id,
                    "name": contact.name if contact else "",
                    "email": (contact.email if contact else "") or "",
                    "total_due": data["total_due"],
                    "oldest_due_date": data["oldest"].isoformat() if data["oldest"] else "",
                    "overdue_amount": overdue,
                }
            )
        customers.sort(key=lambda c: c["total_due"], reverse=True)

        # Get company currency info
        currency_symbol = ""
        currency_position = "Before"
        if self.company:
            await self.company.fetch_related("currency")
            if self.company.currency:
                currency_symbol = self.company.currency.symbol or self.company.currency.name or ""
                currency_position = self.company.currency.position or "Before"

        return {
            "customers": customers,
            "currency_symbol": currency_symbol,
            "currency_position": currency_position,
        }

    @Model.client_callable
    async def action_get_statement(self):
        """
        Get statement data for a single customer.
        Delegates to the free CustomerStatementWizard._get_statement_data().
        """
        if not self.contact:
            raise UserError("Please select a customer.")

        contact_id = self.contact_id
        company_id = self.company_id

        Wizard = get_model("CustomerStatementWizard")
        wizard = await Wizard.new(
            {
                "contact": contact_id,
                "statement_date": self.statement_date or await company_today(self.company_id),
                "company": company_id,
            }
        )
        return await wizard._get_full_statement_data()

    @Model.client_callable
    async def action_generate_report(self, contact_ids=None):
        """
        Generate Customer Statement PDF for one or more customers.
        Called from the CustomerStatements toolbar download button.
        """
        if not contact_ids:
            raise UserError("No customers selected.")

        company_id = self.company_id
        statement_date = self.statement_date or await company_today(self.company_id)

        Wizard = get_model("CustomerStatementWizard")
        statements = []

        for contact_id in contact_ids:
            wizard = await Wizard.new(
                {
                    "contact": contact_id,
                    "statement_date": statement_date,
                    "company": company_id,
                }
            )
            data = await wizard._get_full_statement_data()
            statements.append(data)

        report_action = await get_model("ReportAction").filter(identifier="customer_statement_report").first()

        if not report_action:
            raise UserError("Customer Statement report template not found")

        # For single customer, pass data directly for backwards compatibility
        # For multiple customers, wrap in statements list
        if len(statements) == 1:
            report_data = statements[0]
        else:
            report_data = {"statements": statements}

        return {
            "type": "report",
            "report_id": report_action.id,
            "model": "CustomerStatementData",
            "report_data": report_data,
        }

    @Model.client_callable
    async def action_bulk_send(self, contact_ids=None):
        """
        Send statements to multiple customers via email queue.
        """
        if not contact_ids:
            raise UserError("No customers selected.")

        env = env_ctx.get()
        EmailTemplate = get_model("EmailTemplate")
        template = await EmailTemplate.filter(identifier="customer_statement_send_template").first()

        if not template:
            raise UserError("Customer statement email template not found.")

        company_id = self.company_id
        statement_date = self.statement_date or await company_today(self.company_id)

        sent = 0
        failed = 0
        errors = []

        Wizard = get_model("CustomerStatementWizard")

        for contact_id in contact_ids:
            try:
                Contact = get_model("Contact")
                contact = await Contact.filter(id=contact_id).first()
                if not contact or not contact.email:
                    errors.append(f"{contact.display_name if contact else contact_id}: No email address")
                    failed += 1
                    continue

                # Create wizard instance for this contact
                wizard = await Wizard.new(
                    {
                        "contact": contact_id,
                        "statement_date": statement_date,
                        "company": company_id,
                    }
                )

                # Generate and send the statement
                result = await wizard.action_send_statement()
                sent += 1

            except Exception as e:
                errors.append(f"Contact {contact_id}: {str(e)}")
                failed += 1

        return {
            "sent": sent,
            "failed": failed,
            "errors": errors,
            "message": f"Sent {sent} statement(s). {failed} failed."
            if failed
            else f"Successfully sent {sent} statement(s).",
        }
