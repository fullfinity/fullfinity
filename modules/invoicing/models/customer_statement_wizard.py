from fullfinity.engine.base import *
from datetime import date


class CustomerStatementWizard(Model):
    """
    Transient wizard for generating and sending customer statements.
    Shows outstanding receivable transactions from journal entry lines.
    """

    _transient = True
    _verbose_name = "Customer Statement"

    contact = ManyToOne(
        "Contact",
        related_name="statement_wizards",
        required=True,
        description="Customer",
        on_delete="SET NULL",
    )
    statement_date = Date(
        description="Statement Date",
        required=True,
        default=lambda self: date.today(),
    )
    company = ManyToOne(
        "Company",
        related_name="statement_wizards",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    # Display fields (computed via UI effect)
    contact_name = Char(
        max_length=255,
        description="Customer Name",
        readonly=True,
    )
    total_due = Monetary(
        description="Total Outstanding",
        readonly=True,
        currency_field="active_currency",
    )
    overdue_amount = Monetary(
        description="Overdue Amount",
        readonly=True,
        currency_field="active_currency",
    )
    active_currency = ManyToOne(
        "Currency",
        related_name="statement_wizard_currencies",
        description="Currency",
        store=False,
        on_delete="SET NULL",
    )
    statement_lines = JSON(
        description="Statement Lines",
        readonly=True,
    )

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        if not context:
            return defaults

        contact_id = context.get("default_contact")
        if not contact_id:
            return defaults

        env = env_ctx.get()
        contact = await get_model("Contact").filter(id=contact_id).first()
        if contact:
            defaults["contact"] = contact_id
            defaults["contact_name"] = contact.display_name

        return defaults

    @Model.ui_effect("contact", "statement_date", "company")
    async def compute_statement_preview(self):
        """Populate statement lines and totals when contact/date/company changes."""
        if not self.contact:
            self.statement_lines = []
            self.total_due = 0
            self.overdue_amount = 0
            return

        data = await self._get_statement_data()
        self.statement_lines = data["lines"]
        self.total_due = data["total_due"]
        self.overdue_amount = data["overdue_amount"]
        self.contact_name = data.get("contact_name", "")

        # Set currency
        env = env_ctx.get()
        company_id = env.default_company_id
        if company_id:
            Company = get_model("Company")
            company = await Company.filter(id=company_id).prefetch_related("currency").first()
            if company and company.currency:
                self.active_currency = company.currency

    async def _get_statement_data(self):
        """
        Fetch open receivable items from journal entry lines using amount_residual.
        Only shows items that are not fully reconciled (amount_residual != 0).
        """
        await self.fetch_related("contact", "company")

        env = env_ctx.get()
        contact_id = self.contact.id
        as_of = self.statement_date or date.today()
        company_id = self.company.id if self.company else None
        today = date.today()

        conditions = [
            "je.state = 'Posted'",
            "je.date <= $1",
            "jel.contact_id = $2",
            "a.type = 'Receivable'",
            "ABS(jel.amount_residual) > 0.01",
        ]
        params = [as_of, contact_id]
        param_idx = 3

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
                je.date as entry_date,
                jel.label,
                jel.debit,
                jel.credit,
                jel.amount_residual,
                COALESCE(jel.due_date, je.date) as due_date
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN account a ON a.id = jel.account_id
            WHERE {where_clause}
            ORDER BY COALESCE(jel.due_date, je.date) ASC, je.date ASC, jel.id ASC
        """

        rows = await env.execute_sql(query, *params)

        lines = []
        total_due = 0
        total_overdue = 0
        running_balance = 0

        for row in rows:
            debit = float(row["debit"] or 0)
            credit = float(row["credit"] or 0)
            amount_residual = float(row["amount_residual"] or 0)
            amount_due = abs(amount_residual)
            total_due += amount_due
            running_balance += debit - credit

            due_date = row["due_date"]
            is_overdue = due_date and due_date < today and amount_residual > 0

            if is_overdue:
                total_overdue += amount_due

            lines.append(
                {
                    "date": row["entry_date"].isoformat() if row["entry_date"] else "",
                    "reference": row["label"] or "",
                    "due_date": due_date.isoformat() if due_date else "",
                    "debit": debit,
                    "credit": credit,
                    "balance": running_balance,
                    "original_amount": debit - credit,
                    "amount_due": amount_due,
                }
            )

        contact_name = ""
        if self.contact_id:
            # Fetch a full record (self.contact may be a partial stub, on which the
            # calculated display_name isn't hydrated); filter().first() resolves it.
            contact = await get_model("Contact").filter(id=self.contact_id).first()
            if contact:
                contact_name = contact.display_name or ""

        return {
            "lines": lines,
            "total_due": total_due,
            "overdue_amount": min(max(0, total_overdue), total_due),
            "contact_name": contact_name,
            "statement_date": as_of.isoformat(),
        }

    async def _get_full_statement_data(self):
        """
        Get full statement data for PDF rendering, including contact details
        and aging summary.
        """
        data = await self._get_statement_data()

        await self.fetch_related("contact", "company")
        env = env_ctx.get()

        # Get company details
        company_name = ""
        currency_symbol = ""
        if self.company:
            await self.company.fetch_related("currency")
            company_name = self.company.name or ""
            if self.company.currency:
                currency_symbol = self.company.currency.symbol or self.company.currency.name or ""

        # Get contact address details
        contact_data = {}
        if self.contact:
            await self.contact.fetch_related("country")
            contact_data = {
                "name": self.contact.display_name or "",
                "street": self.contact.street or "",
                "city": self.contact.city or "",
                "zip": self.contact.zip or "",
                "country": self.contact.country.display_name if self.contact.country else "",
                "email": self.contact.email or "",
                "vat": self.contact.tax_number or "",
            }

        # Compute aging buckets from amount_due
        today = date.today()
        buckets = {"Current": 0, "1-30 Days": 0, "31-60 Days": 0, "61-90 Days": 0, "90+ Days": 0}
        for line in data["lines"]:
            amount = line.get("amount_due", 0)
            if amount <= 0:
                continue
            due_date_str = line.get("due_date")
            if not due_date_str:
                buckets["Current"] += amount
                continue
            due_dt = date.fromisoformat(due_date_str)
            days_overdue = (today - due_dt).days
            if days_overdue <= 0:
                buckets["Current"] += amount
            elif days_overdue <= 30:
                buckets["1-30 Days"] += amount
            elif days_overdue <= 60:
                buckets["31-60 Days"] += amount
            elif days_overdue <= 90:
                buckets["61-90 Days"] += amount
            else:
                buckets["90+ Days"] += amount

        data["contact"] = contact_data
        data["company_name"] = company_name
        data["currency_symbol"] = currency_symbol
        data["aging_buckets"] = buckets

        return data

    async def action_print(self):
        """Generate the Customer Statement PDF report."""
        data = await self._get_full_statement_data()

        report_action = await get_model("ReportAction").filter(identifier="customer_statement_report").first()

        if not report_action:
            raise UserError("Customer Statement report template not found")

        await self.fetch_related("contact")
        contact_id = self.contact.id if self.contact else None

        return {
            "type": "report",
            "report_id": report_action.id,
            "model": "CustomerStatementWizard",
            "report_data": data,
            "contact_id": contact_id,
        }

    async def action_send_statement(self):
        """Open the Send Message modal with the statement email template pre-selected."""
        if not self.contact:
            raise UserError("Please select a customer.")

        await self.fetch_related("contact", "company")

        EmailTemplate = get_model("EmailTemplate")
        template = (
            await EmailTemplate.filter(identifier="customer_statement_send_template").prefetch_related("report").first()
        )
        if not template:
            raise UserError("Customer Statement email template not found. Please check module data.")

        contacts = []
        if self.contact:
            contacts.append(
                {
                    "id": self.contact.id,
                    "name": self.contact.display_name or self.contact.name,
                    "email": self.contact.email or "",
                }
            )

        # Pre-render template since wizard is transient (no DB record for frontend to render against)
        from jinja2 import Environment
        from fullfinity.engine.jinja_filters import create_date_filter
        from fullfinity.engine.template_compiler import format_monetary

        date_format, _ = await template._get_language_settings(self)

        # Build currency context for money filter
        currency_context = None
        if self.company:
            await self.company.fetch_related("currency")
            if self.company.currency:
                currency_context = {
                    "symbol": self.company.currency.symbol or self.company.currency.name or "",
                    "position": self.company.currency.position or "Before",
                    "rounding": self.company.currency.rounding or 0.01,
                }

        jinja_env = Environment()
        jinja_env.filters["date"] = create_date_filter(date_format)
        jinja_env.filters["money"] = lambda value, currency=None, show_symbol=True: format_monetary(
            value, currency if currency else currency_context, show_symbol
        )

        tpl_ctx = {
            "contact": {"name": self.contact.display_name or self.contact.name if self.contact else ""},
            "company": {
                "name": self.company.name if self.company else "",
            },
            "statement_date": str(self.statement_date or ""),
            "total_due": self.total_due or 0,
            "overdue_amount": self.overdue_amount or 0,
        }

        rendered_subject = jinja_env.from_string(template.subject).render(**tpl_ctx)
        rendered_body = jinja_env.from_string(template.content).render(**tpl_ctx)

        result = {
            "type": "send_message",
            "model": "CustomerStatementWizard",
            "template_id": template.id,
            "rendered_subject": rendered_subject,
            "rendered_body": rendered_body,
            "contacts": contacts,
        }
        if template.report:
            result["report_id"] = template.report.id

        return result
