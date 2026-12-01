# SPDX-License-Identifier: Apache-2.0
from urllib.parse import urlparse

from fullfinity.engine.base import *


class CollectPaymentWizard(Model):
    """
    Collect an online payment against a document on the customer's behalf.

    Staff confirm the amount and the method; the wizard records the attempt and hands
    over to the checkout page, which is where any payment is actually completed.
    """

    _transient = True
    _verbose_name = "Collect Payment"

    # Document reference
    document_id = Integer(
        required=True,
        description="Document ID",
    )
    document_model = Char(
        max_length=100,
        required=True,
        description="Document Model",
    )

    # Display fields (readonly info)
    document_number = Char(
        max_length=255,
        description="Document",
        readonly=True,
    )
    contact_name = Char(
        max_length=255,
        description="Customer",
        readonly=True,
    )
    total_due = Monetary(
        description="Amount Due",
        readonly=True,
        currency_field="currency",
    )

    # Payment configuration
    amount = Monetary(
        required=True,
        description="Payment Amount",
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="collect_payment_wizards",
        description="Currency",
        on_delete="SET NULL",
    )

    # Integration selection (replaces provider)
    integration = ManyToOne(
        "Integration",
        related_name="collect_payment_wizards",
        required=True,
        description="Payment Method",
        on_delete="SET NULL",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Populate defaults from the active document."""
        defaults = await super()._default_get(context)

        if not context:
            return defaults

        document_id = context.get("default_document_id") or context.get("active_id")
        document_model = context.get("default_document_model", "FinancialDocument")

        if not document_id:
            return defaults

        env = env_ctx.get()

        # Load the document
        DocumentModel = get_model(document_model)
        document = await DocumentModel.filter(id=document_id).first()
        if not document:
            return defaults

        defaults["document_id"] = document_id
        defaults["document_model"] = document_model

        # Get document details based on model
        if document_model == "FinancialDocument":
            await document.fetch_related("contact", "currency", "company")
            defaults["document_number"] = document.number or ""
            defaults["contact_name"] = document.contact.display_name if document.contact else ""
            defaults["total_due"] = document.total_due
            defaults["amount"] = context.get("default_amount") or document.total_due or 0
            defaults["currency"] = document.currency
        elif document_model == "SaleOrder":
            await document.fetch_related("contact", "currency", "company")
            defaults["document_number"] = document.name or ""
            defaults["contact_name"] = document.contact.display_name if document.contact else ""
            defaults["total_due"] = document.total_amount
            defaults["amount"] = context.get("default_amount") or document.total_amount or 0
            defaults["currency"] = document.currency
        else:
            # Generic fallback
            defaults["document_number"] = str(document_id)
            defaults["amount"] = context.get("default_amount", 0)

        return defaults

    async def action_confirm(self):
        """
        Open the checkout page for this payment attempt.

        The gateway session is created by the checkout page itself, not here: an
        abandoned wizard then never leaves a live session behind, and every
        presentation a gateway can ask for — hosted redirect, embedded card form,
        QR — is served by that one page instead of being re-drawn per caller.
        """
        if not self.integration:
            raise UserError("Please select a payment method.")

        if not self.amount or self.amount <= 0:
            raise UserError("Payment amount must be greater than zero.")

        await self.fetch_related("integration", "currency")
        env = env_ctx.get()

        # Verify integration is enabled
        if not await self.integration.is_payment_enabled():
            raise UserError("Selected payment method is not enabled.")

        # Create transaction
        PaymentTransaction = get_model("PaymentTransaction")
        transaction_data = {
            "integration": self.integration.id,
            "amount": self.amount,
            "currency": self.currency.id if self.currency else None,
            "document_model": self.document_model,
            "document_id": self.document_id,
        }

        # The money belongs to the company that raised the document, not to whichever
        # company the collecting user happens to default to — those differ the moment
        # somebody works across two companies, and the payment would be booked in the
        # wrong set of books.
        company_id = env.default_company_id

        # Link to financial document if applicable
        if self.document_model == "FinancialDocument":
            transaction_data["financial_document"] = self.document_id

            # Get contact and company from document
            FinancialDocument = get_model("FinancialDocument")
            doc = await FinancialDocument.filter(id=self.document_id).first()
            if doc:
                await doc.fetch_related("contact", "company")
                if doc.contact:
                    transaction_data["contact"] = doc.contact.id
                if doc.company:
                    company_id = doc.company.id

        transaction_data["company"] = company_id

        # Save the user's current page path on the transaction for post-payment redirect
        current_url = get_request_ctx("current_url")
        if current_url:
            parsed = urlparse(current_url)
            # Same-site only; a page the payer cannot safely be sent back to is dropped
            # rather than refusing the payment.
            return_path = PaymentTransaction.safe_return_path(
                parsed.path + ("?" + parsed.query if parsed.query else "")
            )
            if return_path:
                transaction_data["return_path"] = return_path

        transaction = await PaymentTransaction.create(**transaction_data)

        # Hand over to the checkout page — the surface a payment is actually completed on,
        # whatever the gateway wants to draw. When it resolves, `return_path` above brings
        # this browser back to the document it started from, with the outcome as a toast.
        base_url = await get_app_config("base_url", company_id) or ""
        return {"type": "url", "url": transaction[0].checkout_url(base_url)}
