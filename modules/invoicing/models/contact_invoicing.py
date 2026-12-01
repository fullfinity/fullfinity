# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale

from ._ledger import KEPT_STATES, kept_by_the_books


class ContactInvoicing(Model):
    """
    Extends Contact with invoicing-related balance fields.
    """

    __inherit__ = "Contact"

    # Tax rule for tax mapping
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="contacts",
        description="Tax Rule",
        hint="Apply specific tax rules to this contact",
        on_delete="SET NULL",
    )

    # Payment terms - used as defaults when creating invoices/bills
    customer_payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="customer_contacts",
        description="Customer Payment Terms",
        hint="Default payment terms for customer invoices. If this contact has a parent company, the parent's terms will be used.",
        on_delete="SET NULL",
    )
    vendor_payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="vendor_contacts",
        description="Vendor Payment Terms",
        hint="Default payment terms for vendor bills. If this contact has a parent company, the parent's terms will be used.",
        on_delete="SET NULL",
    )
    vendor_currency = ManyToOne(
        "Currency",
        related_name="supplier_contacts",
        description="Vendor Currency",
        store=True,
        on_delete="SET NULL",
    )
    # Currency every rollup figure on a contact is expressed in — the balances are summed
    # from journal lines, which are in company currency. A contact is usually SHARED (it
    # has no company of its own), so this cannot be a `related_field="company__currency"`
    # path: that resolves to null on exactly the master-data contacts that are the norm,
    # and the amounts then render as bare numbers with no symbol.
    active_currency = ManyToOne(
        "Currency",
        related_name="active_currency_contacts",
        description="Active Currency",
        store=False,
        calculate="compute_active_currency",
        on_delete="SET NULL",
    )

    @Model.calculate()
    async def compute_active_currency(self):
        """The acting company's currency — what the rollup amounts below are summed in."""
        env = env_ctx.get()
        Company = get_model("Company")
        company = (
            await Company.filter(id=env.company_id).prefetch_related("currency").first()
            if env.company_id
            else None
        )
        for record in self:
            record.active_currency = company.currency if company else None

    # Field-bound Alert message shown on the Invoicing tab when this contact belongs to a
    # related company. Empty (self-hiding) for a top-level contact. Billing identity —
    # tax ID, payment terms, credit limit, tax rule — lives on the commercial entity.
    commercial_company_notice = Char(
        calculate="_compute_commercial_company_notice",
        store=False,
        description="Commercial Company Notice",
    )

    @Model.calculate("parent", "parent__name")
    async def _compute_commercial_company_notice(self):
        for record in self:
            if record.parent:
                record.commercial_company_notice = (
                    f"Billing details (tax ID, payment terms, credit) are managed on the "
                    f"related company, {record.parent.name}."
                )
            else:
                record.commercial_company_notice = ""

    # Credit limit settings
    credit_limit = Monetary(
        description="Credit Limit",
        default=0.0,
        hint="Maximum credit allowed for this customer (0 = no limit)",
        currency_field="active_currency",
    )
    credit_limit_on_hold = Boolean(
        default=False,
        description="On Credit Hold",
        hint="Manually put customer on credit hold",
    )

    # Computed balance fields (not stored - calculated on demand)
    # All share compute_balances so the framework calls it only once
    credit_available = Monetary(
        description="Available Credit",
        calculate="compute_balances",
        store=False,
        currency_field="active_currency",
    )
    receivable_balance = Monetary(
        description="Receivable Balance",
        calculate="compute_balances",
        store=False,
        currency_field="active_currency",
    )
    payable_balance = Monetary(
        description="Payable Balance",
        calculate="compute_balances",
        store=False,
        currency_field="active_currency",
    )
    total_invoiced = Monetary(
        description="Total Invoiced",
        calculate="compute_balances",
        store=False,
        currency_field="active_currency",
    )
    total_billed = Monetary(
        description="Total Billed",
        calculate="compute_balances",
        store=False,
        currency_field="active_currency",
    )

    @Model.calculate("credit_limit", "credit_limit_on_hold")
    async def compute_balances(self):
        """
        Compute receivable and payable balances for this contact.
        - Receivable: Outstanding amount on customer invoices (in company currency)
        - Payable: Outstanding amount on vendor bills (in company currency)

        Uses journal entry lines as the source of truth for accurate multi-currency
        balance calculation, since journal entries store amounts in company base currency.

        Filters by active company for multi-company data isolation.
        """
        env = env_ctx.get()
        JournalEntryLine = get_model("JournalEntryLine")
        FinancialDocument = get_model("FinancialDocument")

        # Get active company IDs for multi-company filtering
        company_ids = env.active_company_ids
        if company_ids:
            company_filter = Q(company__in=company_ids)
        else:
            company_filter = Q()

        records = [record for record in self]
        ids = [record.id for record in records if record.id]

        # Three grouped queries for the WHOLE page, not six per contact. The two ledger
        # queries stay separate because they select on the ACCOUNT's type — a relation, and
        # an annotate filter may only test the summed row's own columns. The document
        # totals do select on their own `type`, so those two ride in one query.
        async def _ledger_totals(account_type):
            if not ids:
                return {}
            rows = (
                await JournalEntryLine.filter(
                    Q(contact__in=ids)
                    & company_filter
                    & Q(account__type=account_type)
                    & Q(entry__state="Posted")
                )
                .order_by()
                .annotate(debit_total=Sum("debit"), credit_total=Sum("credit"))
                .group_by("contact__id")
                .all()
            )
            return {
                row["contact__id"]: ((row.get("debit_total") or 0), (row.get("credit_total") or 0))
                for row in rows
            }

        receivable = await _ledger_totals("Receivable")
        payable = await _ledger_totals("Payable")

        documents = {}
        if ids:
            rows = (
                await FinancialDocument.filter(Q(contact__in=ids) & company_filter & Q(state="Posted"))
                .order_by()
                .annotate(
                    invoiced=Sum(
                        "amount_company_currency",
                        filter=Q(type__in=["Customer Invoice", "Debit Note"]),
                    ),
                    billed=Sum(
                        "amount_company_currency",
                        filter=Q(type__in=["Vendor Bill", "Credit Note"]),
                    ),
                )
                .group_by("contact__id")
                .all()
            )
            documents = {
                row["contact__id"]: ((row.get("invoiced") or 0), (row.get("billed") or 0))
                for row in rows
            }

        for record in records:
            receivable_debit, receivable_credit = receivable.get(record.id, (0, 0))
            payable_debit, payable_credit = payable.get(record.id, (0, 0))
            total_invoiced, total_billed = documents.get(record.id, (0, 0))

            record.receivable_balance = max(0, receivable_debit - receivable_credit)
            record.payable_balance = max(0, payable_credit - payable_debit)
            record.total_invoiced = total_invoiced
            record.total_billed = total_billed

            # Credit available (0 if no credit limit set)
            if record.credit_limit and record.credit_limit > 0:
                record.credit_available = max(0, record.credit_limit - record.receivable_balance)
            else:
                record.credit_available = 0.0

    async def check_credit_limit(self, new_amount: float = 0) -> dict:
        """
        Check if customer would exceed credit limit with a new amount.

        Args:
            new_amount: Additional amount to be added (e.g., new invoice amount)

        Returns:
            dict with:
                - exceeded: True if credit limit would be exceeded
                - on_hold: True if customer is manually on credit hold
                - message: Warning message if applicable
                - credit_limit: The credit limit
                - current_receivable: Current outstanding receivables
                - available: Available credit before new amount
        """
        result = {
            "exceeded": False,
            "on_hold": False,
            "message": None,
            "credit_limit": self.credit_limit,
            "current_receivable": 0,
            "available": 0,
        }

        # Check manual credit hold
        if self.credit_limit_on_hold:
            result["on_hold"] = True
            result["message"] = t("{customer} is on credit hold.", customer=self.display_name)
            return result

        # No credit limit set (0 means unlimited)
        if not self.credit_limit or self.credit_limit <= 0:
            return result

        # Calculate current receivables
        await self.compute_balances()
        result["current_receivable"] = self.receivable_balance
        result["available"] = max(0, self.credit_limit - self.receivable_balance)

        # Check if adding new amount would exceed limit
        new_total = self.receivable_balance + new_amount
        if new_total > self.credit_limit:
            result["exceeded"] = True
            over_by = new_total - self.credit_limit
            # Stated in the acting company's currency, which these amounts are summed in.
            env = env_ctx.get()
            company = (
                await get_model("Company").filter(id=env.company_id).prefetch_related("currency").first()
                if env.company_id
                else None
            )
            currency = company.currency if company else None
            result["message"] = t(
                "This would exceed {customer}'s credit limit of {limit} by {over_by}. "
                "Current receivables: {receivables}",
                customer=self.display_name,
                limit=format_monetary(self.credit_limit, currency, locale=await ambient_number_locale()),
                over_by=format_monetary(over_by, currency, locale=await ambient_number_locale()),
                receivables=format_monetary(self.receivable_balance, currency, locale=await ambient_number_locale()),
            )

        return result

    async def action_view_invoices(self):
        """Open a view showing all invoices for this contact."""
        action = await get_model("WindowAction").filter(identifier="financial_document_customer_invoice_action").first()
        if action:
            return await get_action(
                action.id, global_filter=f"Q(contact__eq={self.id})", ctx={"default_contact": self.id}
            )

    async def action_view_bills(self):
        """Open a view showing all bills for this contact."""
        action = await get_model("WindowAction").filter(identifier="financial_document_vendor_bill_action").first()
        if action:
            return await get_action(
                action.id, global_filter=f"Q(contact__eq={self.id})", ctx={"default_contact": self.id}
            )

    async def action_view_open_invoices(self):
        """Open a view showing unpaid invoices for this contact."""
        action = await get_model("WindowAction").filter(identifier="financial_document_customer_invoice_action").first()
        if action:
            return await get_action(
                action.id,
                global_filter=f"Q(contact__eq={self.id}) & Q(state__eq='Posted') & Q(total_due__gt=0)",
                ctx={"default_contact": self.id},
            )

    async def action_view_open_bills(self):
        """Open a view showing unpaid bills for this contact."""
        action = await get_model("WindowAction").filter(identifier="financial_document_vendor_bill_action").first()
        if action:
            return await get_action(
                action.id,
                global_filter=f"Q(contact__eq={self.id}) & Q(state__eq='Posted') & Q(total_due__gt=0)",
                ctx={"default_contact": self.id},
            )

    async def delete(cls, records):
        """A contact a posted booking names is kept: its journal items would lose their
        partner otherwise. Archive it instead (bookkeeping records are retained for as long
        as the law requires)."""
        ids = [r.id for r in records if r.id]
        if ids and await kept_by_the_books("JournalEntryLine", contact__in=ids, entry_state__in=KEPT_STATES):
            raise UserError(
                t("This contact appears on posted journal entries, so it cannot be deleted. Archive it instead.")
            )
        return await super().delete(records)

    async def get_customer_payment_terms(self):
        """
        Get effective customer payment terms.
        Payment terms belong to the commercial entity (Contact.commercial_entity):
        the top-level company of this contact's tree, never the child contact's own,
        otherwise this contact.
        """
        commercial = await self.commercial_entity()
        await commercial.fetch_related("customer_payment_terms")
        return commercial.customer_payment_terms

    async def get_vendor_payment_terms(self):
        """
        Get effective vendor payment terms.
        Payment terms belong to the commercial entity (Contact.commercial_entity):
        the top-level company of this contact's tree, never the child contact's own,
        otherwise this contact.
        """
        commercial = await self.commercial_entity()
        await commercial.fetch_related("vendor_payment_terms")
        return commercial.vendor_payment_terms
