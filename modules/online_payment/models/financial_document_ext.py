from fullfinity.engine.base import *
from fullfinity.engine.core.models.action_builder import get_action


class FinancialDocumentOnlinePayment(Model):
    """
    Extends FinancialDocument with online payment capabilities.
    Adds payment link creation and transaction viewing.
    """

    __inherit__ = "FinancialDocument"

    # Computed fields for online payment status
    has_payment_link = Boolean(
        description="Has Payment Link",
        calculate="compute_online_payment_fields",
        store=False,
    )
    active_payment_link_count = Integer(
        description="Active Payment Links",
        calculate="compute_online_payment_fields",
        store=False,
    )
    online_payment_url = Char(
        max_length=500,
        description="Online Payment URL",
        calculate="compute_online_payment_fields",
        store=False,
    )
    pending_online_payment = Boolean(
        description="Has Pending Online Payment",
        calculate="compute_online_payment_fields",
        store=False,
    )
    online_transaction_count = Integer(
        description="Online Transactions",
        calculate="compute_online_payment_fields",
        store=False,
    )
    can_pay_online = Boolean(
        description="Can Pay Online",
        calculate="compute_can_pay_online",
        store=False,
    )

    @Model.calculate()
    async def compute_online_payment_fields(self):
        """Compute online payment related fields."""
        for record in self:
            env = env_ctx.get()
            PaymentLink = get_model("PaymentLink")
            PaymentTransaction = get_model("PaymentTransaction")

            # Count active payment links
            active_links = await PaymentLink.filter(financial_document=record, state="Active").count()

            record.active_payment_link_count = active_links
            record.has_payment_link = active_links > 0

            # Get the most recent active payment link URL
            if active_links > 0:
                link = await PaymentLink.filter(financial_document=record, state="Active").order_by("id DESC").first()

                if link:
                    # Get base URL from config
                    await record.fetch_related("company")
                    base_url = await get_app_config("base_url", record.company.id if record.company else None) or ""
                    record.online_payment_url = link.get_payment_url(base_url)
                else:
                    record.online_payment_url = ""
            else:
                record.online_payment_url = ""

            # Check for pending transactions
            pending_count = await PaymentTransaction.filter(
                financial_document=record, state__in=["Draft", "Pending", "Authorized"]
            ).count()
            record.pending_online_payment = pending_count > 0

            # Total transaction count
            record.online_transaction_count = await PaymentTransaction.filter(financial_document=record).count()

    @Model.calculate()
    async def compute_can_pay_online(self):
        """Check if online payment is available for this invoice."""
        for record in self:
            # Only customer invoices/debit notes that are posted and not fully paid
            if record.state != "Posted":
                record.can_pay_online = False
                continue

            if record.payment_status == "Paid":
                record.can_pay_online = False
                continue

            if record.type not in ["Customer Invoice", "Debit Note"]:
                record.can_pay_online = False
                continue

            # Check if payment integrations are available
            env = env_ctx.get()
            try:
                Integration = get_model("Integration")
                integrations = await Integration.get_payment_integrations()
                record.can_pay_online = len(integrations) > 0
            except Exception:
                record.can_pay_online = False

    async def action_create_payment_link(self):
        """
        Create a payment link for this document.
        Returns the link and optionally opens email composer.
        """
        if self.state != "Posted":
            raise UserError("Can only create payment links for posted documents.")

        if self.payment_status == "Paid":
            raise UserError("This document is already fully paid.")

        # Check document type - only customer invoices and debit notes make sense
        if self.type not in ["Customer Invoice", "Debit Note"]:
            raise UserError("Payment links can only be created for customer invoices and debit notes.")

        env = env_ctx.get()
        PaymentLink = get_model("PaymentLink")

        # Create the payment link
        link = await PaymentLink.create_for_document(
            self,
            amount=self.total_due,
            expires_days=30,
        )

        # Return action to view the link and optionally send email
        return {
            "type": "wizard",
            "model": "SendPaymentLinkWizard",
            "title": "Payment Link Created",
            "ctx": {
                "default_payment_link": link.id,
                "default_financial_document": self.id,
            },
        }

    async def action_collect_payment(self):
        """
        Open the Collect Payment wizard for online payment collection.
        Allows staff to initiate payment on behalf of customer.
        """
        if self.state != "Posted":
            raise UserError("Can only collect payments for posted documents.")

        if self.payment_status == "Paid":
            raise UserError("This document is already fully paid.")

        return {
            "type": "wizard",
            "model": "CollectPaymentWizard",
            "title": "Collect Payment Online",
            "ctx": {
                "active_id": self.id,
                "default_document_id": self.id,
                "default_document_model": "FinancialDocument",
                "default_amount": self.total_due,
            },
        }

    async def action_view_online_transactions(self):
        """Open a view showing all online transactions for this document."""
        return await get_action(
            model="PaymentTransaction",
            global_filter=f"Q(financial_document__eq={self.id})",
        )

    async def action_view_payment_links(self):
        """Open a view showing all payment links for this document."""
        return await get_action(
            model="PaymentLink",
            global_filter=f"Q(financial_document__eq={self.id})",
        )

    async def action_copy_payment_link(self):
        """
        Get the payment link URL for copying.
        Returns the URL in a format the frontend can use to copy to clipboard.
        """
        if not self.has_payment_link:
            raise UserError("No active payment link exists. Create one first.")

        await self.compute_online_payment_fields()

        return {
            "type": "notification",
            "title": "Payment Link",
            "message": self.online_payment_url,
            "copy_to_clipboard": self.online_payment_url,
        }

    async def action_pay_online(self):
        """
        Portal action: Initiate online payment.

        If only one payment integration is available, redirects directly to provider.
        If multiple integrations, returns data for frontend to show provider selection modal.
        """
        if self.state != "Posted":
            raise UserError("This invoice is not yet posted.")

        if self.payment_status == "Paid":
            raise UserError("This invoice is already paid.")

        env = env_ctx.get()
        Integration = get_model("Integration")

        # Get available payment integrations
        integrations = await Integration.get_payment_integrations()
        if not integrations:
            raise UserError("No payment methods are configured. Please contact support.")

        await self.fetch_related("company", "currency")

        # If only one integration, initiate payment directly
        if len(integrations) == 1:
            integration = integrations[0]
            return await self._initiate_payment_with_integration(integration)

        # Multiple integrations - return data for frontend modal
        integration_list = []
        for i in integrations:
            integration_list.append(
                {
                    "id": i.id,
                    "name": i.name,
                    "display_name": i.get_payment_display_name(),
                }
            )

        return {
            "type": "payment_selection",
            "integrations": integration_list,
            "amount": float(self.total_due),
            "currency": self.currency.name if self.currency else "",
            "document_id": self.id,
            "document_model": "FinancialDocument",
        }

    async def _initiate_payment_with_integration(self, integration):
        """
        Initiate payment with a specific integration.
        Creates transaction and returns redirect URL.
        """
        env = env_ctx.get()
        PaymentTransaction = get_model("PaymentTransaction")

        await self.fetch_related("company", "currency", "contact")

        # Create transaction with return_path for post-payment redirect
        transaction = await PaymentTransaction.create(
            integration=integration.id,
            financial_document=self.id,
            document_model="FinancialDocument",
            document_id=self.id,
            amount=self.total_due,
            currency=self.currency.id if self.currency else None,
            contact=self.contact.id if self.contact else None,
            company=self.company.id if self.company else None,
            return_path=f"/portal/invoices/{self.id}",
        )

        base_url = await get_app_config("base_url", self.company.id if self.company else None) or ""

        return_url = f"{base_url}/api/online_payment/return"
        cancel_url = f"{base_url}/api/online_payment/cancel"

        # Initiate with integration
        result = await transaction.initiate_payment(
            return_url=return_url,
            cancel_url=cancel_url,
        )

        # Handle based on integration type
        redirect_url = result.get("redirect_url") or result.get("checkout_url")
        if redirect_url:
            return {"type": "url", "url": redirect_url}

        # For embedded JS or other types, return the full result
        return {
            "type": "payment_initiated",
            "transaction_id": transaction.id,
            "reference": transaction.reference,
            **result,
        }
