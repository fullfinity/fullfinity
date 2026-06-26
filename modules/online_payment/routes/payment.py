"""
Online Payment Controller

Provides API endpoints for:
- Getting available payment integrations
- Initiating payments
- Checking transaction status
- Handling payment returns

Also provides payment link pages for customer self-service.
"""

from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from fullfinity.engine.base import env_ctx, get_app_config, get_model
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.exceptions import AccessError, MissingError, UserError


class OnlinePaymentController(Controller):
    """
    Online Payment controller - extends 'web' to inherit theme support.
    """

    _name = "online_payment"
    __inherit__ = "web"

    def _get_redirect_url(self, transaction, status: str) -> str | None:
        """
        Build redirect URL from transaction's stored return_path.

        Args:
            transaction: PaymentTransaction with return_path set
            status: Payment status (success, failed, cancelled)

        Returns:
            Redirect URL or None if no return_path stored
        """
        return_path = transaction.return_path if transaction else None
        if not return_path or not return_path.startswith("/"):
            return None

        messages = {
            "success": ("Payment Successful", "The payment was processed successfully.", "green"),
            "failed": ("Payment Failed", "The payment could not be processed.", "red"),
            "cancelled": ("Payment Cancelled", "The payment was cancelled.", "orange"),
        }
        title, message, color = messages.get(status, ("Payment", "Payment processed.", "blue"))
        notify = urlencode({"notify_title": title, "notify_message": message, "notify_color": color})

        separator = "&" if "?" in return_path else "?"
        return f"{return_path}{separator}{notify}"

    # =========================================================================
    # API Endpoints (for admin app and portal)
    # =========================================================================

    @route("/api/online_payment/integrations", methods=["GET"], auth="user")
    async def get_integrations(self, request: Request):
        """
        Get available payment integrations.

        Query params:
        - document_id: Optional document ID
        - model: Optional document model (default: FinancialDocument)
        """
        env = env_ctx.get()
        Integration = get_model("Integration")

        integrations = await Integration.get_payment_integrations()

        result = []
        for i in integrations:
            await i.fetch_related("module")
            result.append(
                {
                    "id": i.id,
                    "name": i.name,
                    "display_name": i.get_payment_display_name(),
                    "integration_type": i.payment_integration_type,
                    "module_identifier": i.module.identifier if i.module else None,
                }
            )

        return JSONResponse({"integrations": result})

    @route("/api/online_payment/initiate", methods=["POST"], auth="user")
    async def initiate_payment(self, request: Request):
        """
        Create a payment transaction and get integration instructions.

        JSON body:
        - integration_id: Payment integration ID
        - document_id: Document ID (invoice, sale order, etc.)
        - model: Document model (default: FinancialDocument)
        - amount: Payment amount
        - return_url: Optional URL to redirect after payment
        - cancel_url: Optional URL to redirect if cancelled
        - pending_action_data: Optional data for post-payment actions (e.g., signature_data)
        """
        env = env_ctx.get()
        data = await request.json()

        integration_id = data.get("integration_id")
        document_id = data.get("document_id")
        model = data.get("model", "FinancialDocument")
        amount = data.get("amount")
        return_path = data.get("return_path")
        pending_action_data = data.get("pending_action_data")

        if not integration_id:
            raise UserError("Payment integration is required.")

        Integration = get_model("Integration")
        integration = await Integration.filter(id=integration_id).first()
        if not integration:
            raise MissingError("Payment integration not found.")

        if not await integration.is_payment_enabled():
            raise UserError("Payment integration is not enabled.")

        # Get document and validate
        company_id = env.user.company_id if env.user else None

        if document_id:
            DocumentModel = get_model(model)
            document = await DocumentModel.filter(id=document_id).first()
            if not document:
                raise MissingError(f"{model} not found.")
            await document.fetch_related("currency", "contact", "company")

            if not amount:
                # FinancialDocument has total_due (after payments), SaleOrder has total
                if model == "FinancialDocument":
                    amount = document.total_due
                else:
                    amount = document.total

            if document.company:
                company_id = document.company.id

        if not amount or amount <= 0:
            raise UserError("Invalid payment amount.")

        # Create transaction
        PaymentTransaction = get_model("PaymentTransaction")
        transaction_data = {
            "integration": integration_id,
            "amount": amount,
            "company": company_id,
        }

        if document_id:
            transaction_data["document_model"] = model
            transaction_data["document_id"] = document_id

            if model == "FinancialDocument":
                transaction_data["financial_document"] = document_id

            if document.currency:
                transaction_data["currency"] = document.currency.id
            if document.contact:
                transaction_data["contact"] = document.contact.id

        # Add pending action data (e.g., signature_data for SaleOrder confirmation)
        if pending_action_data:
            transaction_data["pending_action_data"] = pending_action_data

        # Store return path for post-payment redirect
        if return_path:
            transaction_data["return_path"] = return_path

        transaction = await PaymentTransaction.create(**transaction_data)

        # Build gateway return/cancel URLs (simple, no encoded state)
        base_url = await get_app_config("base_url", company_id) or ""
        return_url = f"{base_url}/api/online_payment/return"
        cancel_url = f"{base_url}/api/online_payment/cancel"

        # Initiate with integration
        result = await transaction.initiate_payment(
            return_url=return_url,
            cancel_url=cancel_url,
        )

        return JSONResponse(result)

    @route("/api/online_payment/transaction/{transaction_id}", methods=["GET"], auth="user")
    async def get_transaction(self, request: Request, transaction_id: int):
        """Get transaction status."""
        env = env_ctx.get()
        PaymentTransaction = get_model("PaymentTransaction")

        transaction = await PaymentTransaction.filter(id=transaction_id).first()
        if not transaction:
            raise MissingError("Transaction not found.")

        await transaction.fetch_related("integration", "currency")

        return JSONResponse(
            {
                "id": transaction.id,
                "reference": transaction.reference,
                "state": transaction.state,
                "amount": transaction.amount,
                "currency": transaction.currency.name if transaction.currency else None,
                "gateway_reference": transaction.gateway_reference,
                "error_message": transaction.error_message,
                "initiated_at": transaction.initiated_at.isoformat() if transaction.initiated_at else None,
                "completed_at": transaction.completed_at.isoformat() if transaction.completed_at else None,
            }
        )

    @route("/api/online_payment/return", methods=["GET"], auth="public")
    async def payment_return(self, request: Request):
        """
        Handle return from redirect-based payment integrations.
        Looks up transaction and processes the return.
        """
        env = env_ctx.get()
        params = dict(request.query_params)

        # Get transaction from reference
        txn_ref = params.get("txn") or params.get("reference")
        if not txn_ref:
            return HTMLResponse("<h1>Payment Error</h1><p>No transaction reference found.</p>", status_code=400)

        PaymentTransaction = get_model("PaymentTransaction")
        transaction = await PaymentTransaction.filter(reference=txn_ref).first()

        if not transaction:
            return HTMLResponse("<h1>Payment Error</h1><p>Transaction not found.</p>", status_code=404)

        await transaction.fetch_related("integration", "payment_link")

        # Let integration process the return
        try:
            result = await transaction.integration.process_return(params)

            if result.get("status") == "captured":
                await transaction.process_gateway_response(
                    status="captured",
                    gateway_reference=result.get("gateway_reference"),
                    raw_response=params,
                )

            # Redirect back with success status
            redirect_url = self._get_redirect_url(transaction, "success")
            if redirect_url:
                return RedirectResponse(url=redirect_url)

            # Fallback: redirect to portal invoice page if payment link exists
            if transaction.payment_link and transaction.payment_link.financial_document:
                fd = transaction.payment_link.financial_document
                doc_id = fd.id
                notify = urlencode(
                    {
                        "notify_title": "Payment Successful",
                        "notify_message": "The payment was processed successfully.",
                        "notify_color": "green",
                    }
                )
                return RedirectResponse(url=f"/portal/invoices/{doc_id}?{notify}")

            return HTMLResponse("<h1>Payment Successful</h1><p>Thank you for your payment!</p>")

        except Exception as e:
            await transaction.process_gateway_response(
                status="failed",
                error_message=str(e),
                raw_response=params,
            )

            # Redirect back with error status
            redirect_url = self._get_redirect_url(transaction, "failed")
            if redirect_url:
                return RedirectResponse(url=redirect_url)

            # Fallback: redirect to portal invoice page if payment link exists
            if transaction.payment_link and transaction.payment_link.financial_document:
                fd = transaction.payment_link.financial_document
                doc_id = fd.id
                notify = urlencode(
                    {
                        "notify_title": "Payment Failed",
                        "notify_message": "The payment could not be processed.",
                        "notify_color": "red",
                    }
                )
                return RedirectResponse(url=f"/portal/invoices/{doc_id}?{notify}")

            return HTMLResponse(f"<h1>Payment Error</h1><p>{e}</p>", status_code=400)

    @route("/api/online_payment/cancel", methods=["GET"], auth="public")
    async def payment_cancel(self, request: Request):
        """Handle cancelled payments from redirect flow."""
        params = dict(request.query_params)
        txn_ref = params.get("txn") or params.get("reference")

        if txn_ref:
            env = env_ctx.get()
            PaymentTransaction = get_model("PaymentTransaction")
            transaction = await PaymentTransaction.filter(reference=txn_ref).first()

            if transaction:
                await transaction.process_gateway_response(
                    status="cancelled",
                    raw_response=params,
                )
                await transaction.fetch_related("payment_link")

                # Redirect back with cancelled status
                redirect_url = self._get_redirect_url(transaction, "cancelled")
                if redirect_url:
                    return RedirectResponse(url=redirect_url)

                # Fallback: redirect to portal invoice page if payment link exists
                if transaction.payment_link and transaction.payment_link.financial_document:
                    fd = transaction.payment_link.financial_document
                    doc_id = fd.id
                    notify = urlencode(
                        {
                            "notify_title": "Payment Cancelled",
                            "notify_message": "The payment was cancelled.",
                            "notify_color": "orange",
                        }
                    )
                    return RedirectResponse(url=f"/portal/invoices/{doc_id}?{notify}")

        return HTMLResponse("<h1>Payment Cancelled</h1><p>Your payment was cancelled.</p>")

    # =========================================================================
    # Payment Link API (for portal PaymentButton component)
    # =========================================================================

    @route("/api/online_payment/link/initiate", methods=["POST"], auth="public")
    async def link_initiate_payment(self, request: Request):
        """
        Initiate payment from a payment link.
        """
        env = env_ctx.get()
        data = await request.json()

        link_code = data.get("link_code")
        token = data.get("token")
        integration_id = data.get("integration_id")
        source = data.get("source")  # portal or admin
        return_path = data.get("return_path") or data.get("return_to")  # app path for post-payment redirect

        PaymentLink = get_model("PaymentLink")
        link = await PaymentLink.find_by_code(link_code, token)

        if not link:
            raise AccessError("Invalid or expired payment link.")

        is_valid, reason = await link.is_valid()
        if not is_valid:
            raise UserError(reason)

        await link.fetch_related("financial_document", "currency", "contact", "company")

        Integration = get_model("Integration")
        integration = await Integration.filter(id=integration_id).first()
        if not integration:
            raise MissingError("Payment integration not found.")

        if not await integration.is_payment_enabled():
            raise UserError("Payment integration is not enabled.")

        # Default return path to portal invoice page if not provided
        if not return_path and link.financial_document:
            return_path = f"/portal/invoices/{link.financial_document.id}"

        # Create transaction with return_path stored
        PaymentTransaction = get_model("PaymentTransaction")
        transaction = await PaymentTransaction.create(
            integration=integration_id,
            payment_link=link.id,
            financial_document=link.financial_document.id if link.financial_document else None,
            amount=link.amount,
            currency=link.currency.id if link.currency else None,
            contact=link.contact.id if link.contact else None,
            company=link.company.id if link.company else None,
            return_path=return_path,
        )

        base_url = await get_app_config("base_url", link.company.id if link.company else None) or ""
        return_url = f"{base_url}/api/online_payment/return"
        cancel_url = f"{base_url}/api/online_payment/cancel"

        result = await transaction.initiate_payment(
            return_url=return_url,
            cancel_url=cancel_url,
        )

        return JSONResponse(result)
