from fullfinity.engine.base import *
from datetime import date


class CustomerStatementData(Model):
    """
    Transient model for the enterprise Customer Statements client action.
    Provides customer list with balances and delegates to the community
    CustomerStatementWizard for per-customer statement data.
    """

    _verbose_name = "Customer Statement Data"
    _transient = True

    statement_date = Date(
        description="Statement Date",
        default=lambda self: date.today(),
    )
    company = ManyToOne(
        "Company",
        related_name="customer_statement_data_records",
        description="Company",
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

    async def action_get_customers(self):
        """
        Return a list of customers with outstanding receivable balances.
        Uses amount_residual on JEL to show only open items.
        """
        env = env_ctx.get()
        as_of = self.statement_date or date.today()
        company_id = self.company_id
        today = date.today()

        conditions = [
            "je.state = 'Posted'",
            "je.date <= $1",
            "jel.contact_id IS NOT NULL",
            "a.type = 'Receivable'",
            "ABS(jel.amount_residual) > 0.01",
        ]
        params = [as_of]
        param_idx = 2

        if company_id:
            conditions.append(f"je.company_id = ${param_idx}")
            conditions.append(f"""(
                NOT EXISTS (SELECT 1 FROM fkaccountcompany ac WHERE ac.account_id = a.id)
                OR EXISTS (SELECT 1 FROM fkaccountcompany ac WHERE ac.account_id = a.id AND ac.company_id = ${param_idx})
            )""")
            params.append(company_id)
            param_idx += 1

        where_clause = " AND ".join(conditions)

        query = f"""
            SELECT
                c.id as contact_id,
                c.name as contact_name,
                c.email as contact_email,
                COALESCE(SUM(ABS(jel.amount_residual)), 0) as total_due,
                MIN(COALESCE(jel.due_date, je.date)) as oldest_due_date,
                COALESCE(SUM(
                    CASE WHEN COALESCE(jel.due_date, je.date) < CURRENT_DATE
                         AND jel.amount_residual > 0
                    THEN jel.amount_residual
                    ELSE 0 END
                ), 0) as overdue_amount
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN account a ON a.id = jel.account_id
            LEFT JOIN contact c ON c.id = jel.contact_id
            WHERE {where_clause}
            GROUP BY c.id, c.name, c.email
            HAVING COALESCE(SUM(ABS(jel.amount_residual)), 0) > 0.01
            ORDER BY total_due DESC
        """

        rows = await env.execute_sql(query, *params)

        customers = []
        for row in rows:
            total_due = float(row["total_due"])
            overdue = float(row["overdue_amount"])

            if self.overdue_only and overdue <= 0:
                continue

            customers.append(
                {
                    "id": row["contact_id"],
                    "name": row["contact_name"] or "",
                    "email": row["contact_email"] or "",
                    "total_due": total_due,
                    "oldest_due_date": row["oldest_due_date"].isoformat() if row["oldest_due_date"] else "",
                    "overdue_amount": overdue,
                }
            )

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

    async def action_get_statement(self):
        """
        Get statement data for a single customer.
        Delegates to the community CustomerStatementWizard._get_statement_data().
        """
        if not self.contact:
            raise UserError("Please select a customer.")

        contact_id = self.contact_id
        company_id = self.company_id

        Wizard = get_model("CustomerStatementWizard")
        wizard = await Wizard.new(
            {
                "contact": contact_id,
                "statement_date": self.statement_date or date.today(),
                "company": company_id,
            }
        )
        return await wizard._get_full_statement_data()

    async def action_generate_report(self, contact_ids=None):
        """
        Generate Customer Statement PDF for one or more customers.
        Called from the CustomerStatements toolbar download button.
        """
        if not contact_ids:
            raise UserError("No customers selected.")

        company_id = self.company_id
        statement_date = self.statement_date or date.today()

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
        statement_date = self.statement_date or date.today()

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
