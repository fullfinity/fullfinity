from urllib.parse import urlparse

from fullfinity.engine.base import *


class CollectPaymentWizard(Model):
    """
    Transient wizard for collecting online payments.
    Allows staff to select a payment integration and initiate payment collection.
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

    # Return URLs (optional, for embedded forms)
    return_url = Char(
        max_length=500,
        description="Return URL",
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
            defaults["total_due"] = document.total_due or 0
            defaults["amount"] = context.get("default_amount") or document.total_due or 0
            defaults["currency"] = document.currency.id if document.currency else None
        elif document_model == "SaleOrder":
            await document.fetch_related("contact", "currency", "company")
            defaults["document_number"] = document.name or ""
            defaults["contact_name"] = document.contact.display_name if document.contact else ""
            defaults["total_due"] = document.total_amount or 0
            defaults["amount"] = context.get("default_amount") or document.total_amount or 0
            defaults["currency"] = document.currency.id if document.currency else None
        else:
            # Generic fallback
            defaults["document_number"] = str(document_id)
            defaults["amount"] = context.get("default_amount", 0)

        return defaults

    async def action_confirm(self):
        """
        Initiate payment with the selected integration.
        Returns appropriate action based on integration's type.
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

        # Get company from env context
        company_id = env.default_company_id

        # Create transaction
        PaymentTransaction = get_model("PaymentTransaction")
        transaction_data = {
            "integration": self.integration.id,
            "amount": self.amount,
            "currency": self.currency.id if self.currency else None,
            "company": company_id,
            "document_model": self.document_model,
            "document_id": self.document_id,
        }

        # Link to financial document if applicable
        if self.document_model == "FinancialDocument":
            transaction_data["financial_document"] = self.document_id

            # Get contact from document
            FinancialDocument = get_model("FinancialDocument")
            doc = await FinancialDocument.filter(id=self.document_id).first()
            if doc:
                await doc.fetch_related("contact")
                if doc.contact:
                    transaction_data["contact"] = doc.contact.id

        # Save the user's current page path on the transaction for post-payment redirect
        current_url = get_request_ctx("current_url")
        if current_url:
            parsed = urlparse(current_url)
            transaction_data["return_path"] = parsed.path + ("?" + parsed.query if parsed.query else "")

        transaction = await PaymentTransaction.create(**transaction_data)

        # Build gateway return/cancel URLs (simple, no encoded state)
        base_url = await get_app_config("base_url", company_id) or ""
        return_url = f"{base_url}/api/online_payment/return"
        cancel_url = f"{base_url}/api/online_payment/cancel"

        # Initiate payment with integration
        result = await transaction.initiate_payment(
            return_url=return_url,
            cancel_url=cancel_url,
        )

        integration_type = self.integration.payment_integration_type or "Redirect"

        # Return based on integration type
        if integration_type == "Redirect":
            redirect_url = result.get("redirect_url") or result.get("checkout_url")
            if redirect_url:
                return {"type": "url", "url": redirect_url}
            raise UserError("Integration did not return a redirect URL.")

        if integration_type == "Embedded JS":
            # Open embedded payment form wizard
            return {
                "type": "wizard",
                "model": "EmbeddedPaymentWizard",
                "title": f"Pay with {self.integration.get_payment_display_name()}",
                "ctx": {
                    "default_transaction_id": transaction.id,
                    "client_config": result.get("client_config", {}),
                },
            }

        if integration_type == "QR Code":
            # Open QR code display wizard
            return {
                "type": "wizard",
                "model": "QRPaymentWizard",
                "title": "Scan to Pay",
                "ctx": {
                    "default_transaction_id": transaction.id,
                    "qr_data": result.get("qr_data"),
                    "qr_image_url": result.get("qr_image_url"),
                },
            }

        raise UserError(f"Unsupported integration type: {integration_type}")


class EmbeddedPaymentWizard(Model):
    """
    Wizard for displaying embedded payment forms (Stripe Elements, Razorpay, etc.).
    The actual payment form is rendered by integration-specific JavaScript.
    """

    _transient = True
    _verbose_name = "Payment Form"

    transaction_id = Integer(
        required=True,
        description="Transaction ID",
    )
    transaction_reference = Char(
        max_length=50,
        description="Transaction Reference",
        readonly=True,
    )
    amount = Monetary(
        description="Amount",
        readonly=True,
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="embedded_payment_wizards",
        on_delete="SET NULL",
    )
    integration_name = Char(
        max_length=100,
        description="Payment Method",
        readonly=True,
    )
    client_config = JSON(
        description="Client Configuration",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Load transaction details."""
        defaults = await super()._default_get(context)

        if not context:
            return defaults

        transaction_id = context.get("default_transaction_id")
        if not transaction_id:
            return defaults

        env = env_ctx.get()
        PaymentTransaction = get_model("PaymentTransaction")
        transaction = await PaymentTransaction.filter(id=transaction_id).first()

        if transaction:
            await transaction.fetch_related("integration", "currency")
            defaults["transaction_id"] = transaction_id
            defaults["transaction_reference"] = transaction.reference
            defaults["amount"] = transaction.amount
            defaults["currency"] = transaction.currency.id if transaction.currency else None
            defaults["integration_name"] = (
                transaction.integration.get_payment_display_name() if transaction.integration else ""
            )
            defaults["client_config"] = context.get("client_config", {})

        return defaults

    async def action_payment_completed(self):
        """Called when embedded payment form reports success."""
        env = env_ctx.get()
        PaymentTransaction = get_model("PaymentTransaction")
        transaction = await PaymentTransaction.filter(id=self.transaction_id).first()

        if transaction and transaction.state == "Captured":
            return {
                "type": "close",
                "reload": True,
                "notification": {
                    "title": "Payment Successful",
                    "message": f"Payment {transaction.reference} has been processed.",
                    "type": "success",
                },
            }

        return {
            "type": "close",
            "reload": True,
        }

    async def action_payment_failed(self):
        """Called when embedded payment form reports failure."""
        return {
            "type": "close",
            "reload": True,
            "notification": {
                "title": "Payment Failed",
                "message": "The payment could not be processed. Please try again.",
                "type": "error",
            },
        }


class QRPaymentWizard(Model):
    """
    Wizard for displaying QR code payments.
    Polls for payment completion.
    """

    _transient = True
    _verbose_name = "QR Payment"

    transaction_id = Integer(
        required=True,
        description="Transaction ID",
    )
    transaction_reference = Char(
        max_length=50,
        description="Transaction Reference",
        readonly=True,
    )
    amount = Monetary(
        description="Amount",
        readonly=True,
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="qr_payment_wizards",
        on_delete="SET NULL",
    )
    qr_data = Char(
        max_length=1000,
        description="QR Code Data",
    )
    qr_image_url = Char(
        max_length=500,
        description="QR Code Image URL",
    )
    status = Selection(
        choices=["Waiting", "Processing", "Completed", "Failed"],
        default="Waiting",
        description="Status",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Load transaction details."""
        defaults = await super()._default_get(context)

        if not context:
            return defaults

        transaction_id = context.get("default_transaction_id")
        if not transaction_id:
            return defaults

        env = env_ctx.get()
        PaymentTransaction = get_model("PaymentTransaction")
        transaction = await PaymentTransaction.filter(id=transaction_id).first()

        if transaction:
            await transaction.fetch_related("currency")
            defaults["transaction_id"] = transaction_id
            defaults["transaction_reference"] = transaction.reference
            defaults["amount"] = transaction.amount
            defaults["currency"] = transaction.currency.id if transaction.currency else None
            defaults["qr_data"] = context.get("qr_data", "")
            defaults["qr_image_url"] = context.get("qr_image_url", "")

        return defaults

    async def action_check_status(self):
        """Check payment status (for polling)."""
        env = env_ctx.get()
        PaymentTransaction = get_model("PaymentTransaction")
        transaction = await PaymentTransaction.filter(id=self.transaction_id).first()

        if not transaction:
            return {"status": "Failed", "message": "Transaction not found"}

        if transaction.state == "Captured":
            return {
                "status": "Completed",
                "message": "Payment received!",
                "close": True,
            }
        elif transaction.state == "Failed":
            return {
                "status": "Failed",
                "message": transaction.error_message or "Payment failed",
            }
        elif transaction.state in ("Pending", "Authorized"):
            return {"status": "Processing"}
        else:
            return {"status": "Waiting"}
