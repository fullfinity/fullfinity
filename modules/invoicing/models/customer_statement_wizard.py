# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._ledger import check_books, open_items_as_of
from fullfinity.engine.template_compiler import currency_display_dict
from datetime import date
from fullfinity.engine.jinja_filters import text_environment, untrusted_environment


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
        filter="Q(is_customer=True) & Q(entity_type__neq='Address') & Q(journal_entry_lines__account__type='Receivable') & Q(journal_entry_lines__entry_state='Posted')",
    )
    statement_date = Date(
        description="Statement Date",
        required=True,
        default=lambda self: company_today(),
        hint="The statement shows the balance and open items as they stood at the end of this day.",
    )
    company = ManyToOne(
        "Company",
        related_name="statement_wizards",
        description="Company",
        required=True,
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
    # The statement's company's currency — what the totals are in, and what the printed
    # statement shows. Derived from `company`, never from whoever is signed in: the two can
    # differ, and the preview and the document must not.
    active_currency = ManyToOne(
        "Currency",
        related_name="statement_wizard_currencies",
        description="Currency",
        related_field="company__currency",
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

        contact = await get_model("Contact").filter(id=contact_id).first()
        if contact:
            defaults["contact"] = contact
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

    async def _get_statement_data(self):
        """The customer's open receivable items as they stood at the end of the statement
        date, oldest due first.

        Each item's amount due is what was still open on it THAT day, SIGNED: a payment or
        credit note not yet set against an invoice is money the customer has already paid,
        so it lowers what they owe. (The statement used to add every residual's absolute
        value, so an unapplied payment of 30 against an invoice of 100 told the customer
        they owed 130.) A statement dated in the past is the one the customer would have
        received that day — a payment made since does not close an item on it
        (`open_items_as_of`). Overdue is judged against the statement date too. Read through
        the ORM for the statement's company only, in its currency.
        """
        await self.fetch_related("contact", "company")
        await check_books(self.company)
        company_id = self.company.id
        as_of = self.statement_date or await company_today(self.company_id)

        with as_company(company_id):
            items = await open_items_as_of(company_id, as_of, "Receivable", contact_id=self.contact.id)
        dated = sorted(
            ((line.entry.date, line, residual) for line, residual in items),
            key=lambda item: (item[1].due_date or item[0], item[0], item[1].id),
        )

        lines = []
        total_due = 0.0
        total_overdue = 0.0
        running_balance = 0.0
        for entry_date, line, amount_due in dated:
            total_due += amount_due
            running_balance += line.debit - line.credit
            due_date = line.due_date or entry_date
            if due_date < as_of and amount_due > 0:
                total_overdue += amount_due
            lines.append(
                {
                    "date": entry_date.isoformat(),
                    "reference": line.label or "",
                    "due_date": due_date.isoformat(),
                    "debit": line.debit,
                    "credit": line.credit,
                    "balance": running_balance,
                    "original_amount": line.debit - line.credit,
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
            # What is overdue never exceeds what is owed, once credits are set against it.
            "overdue_amount": max(0.0, min(total_overdue, total_due)),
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

        # Aging buckets from amount_due, aged as of the statement date.
        as_of = date.fromisoformat(data["statement_date"])
        buckets = {"Current": 0, "1-30 Days": 0, "31-60 Days": 0, "61-90 Days": 0, "90+ Days": 0}
        for line in data["lines"]:
            # A credit (an unapplied payment) is current: it is the customer's money now.
            amount = line.get("amount_due", 0)
            if amount <= 0:
                buckets["Current"] += amount
                continue
            due_date_str = line.get("due_date")
            if not due_date_str:
                buckets["Current"] += amount
                continue
            due_dt = date.fromisoformat(due_date_str)
            days_overdue = (as_of - due_dt).days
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

        # A customer that is a company usually keeps no email of its own — the address
        # belongs to the person underneath it. Naming the company here handed the composer
        # a contact the send would refuse, so a statement for one could not go out at all.
        contacts = await self.contact.send_message_contacts() if self.contact else []

        # Pre-render template since wizard is transient (no DB record for frontend to render against)
        from jinja2 import Environment
        from fullfinity.engine.jinja_filters import (
            create_date_filter,
            create_translate_function,
            load_translations_for_language,
            get_number_locale,
        )
        from fullfinity.engine.template_compiler import format_monetary, format_number

        date_format, language_id = await template._get_language_settings(self)

        # Build currency context for money filter
        currency_context = None
        if self.company:
            await self.company.fetch_related("currency")
            if self.company.currency:
                currency_context = currency_display_dict(self.company.currency)
                # A currency with no symbol falls back to its code, so a statement never
                # prints a bare number where an amount was meant.
                currency_context["symbol"] = currency_context["symbol"] or self.company.currency.name or ""

        # Same env shape as the shared email render path (EmailTemplate.render_template): the
        # body is an editable EmailTemplate whose text is wrapped in `{{ t('…') }}`, so the
        # translator global and the `|date`/`|money`/`|number` filters must all be present or
        # the render dies on the first placeholder.
        translations = await load_translations_for_language(env_ctx.get(), language_id)
        # Punctuation from the statement's own language, like the email path it mirrors.
        number_format = await get_number_locale(env_ctx.get(), language_id=language_id)

        # The body is HTML holding the customer's own data, so escaped; the subject is plain
        # text and renders through the unescaped overlay (see `build_render_context`).
        jinja_env = untrusted_environment(autoescape=True)
        jinja_env.filters["date"] = create_date_filter(date_format)
        jinja_env.filters["number"] = lambda value, decimals=None, rounding=None: format_number(
            value, decimals, rounding, locale=number_format
        )
        jinja_env.globals["t"] = create_translate_function(translations)
        jinja_env.filters["money"] = lambda value, currency=None, show_symbol=True: format_monetary(
            value, currency if currency else currency_context, show_symbol, locale=number_format
        )

        tpl_ctx = {
            "contact": {"name": self.contact.display_name or self.contact.name if self.contact else ""},
            "company": {
                "name": self.company.name if self.company else "",
            },
            "statement_date": str(self.statement_date or ""),
            "total_due": self.total_due,
            "overdue_amount": self.overdue_amount,
        }

        rendered_subject = text_environment(jinja_env).from_string(template.subject).render(**tpl_ctx)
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
