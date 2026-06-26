from fullfinity.engine.base import *

import httpx
import logging

logger = logging.getLogger(__name__)

MOLLIE_API_URL = "https://api.mollie.com/v2"


class MollieIntegration(Model):
    """Extends Integration with Mollie-specific fields and methods."""

    __inherit__ = "Integration"

    # Mollie-specific fields (stored on Integration, company_scoped)
    # The API key prefix (test_ or live_) determines the mode.
    mollie_api_key = Char(
        max_length=255,
        description="API Key",
        hint="test_... or live_...",
        company_scoped=True,
    )

    async def _is_mollie(self) -> bool:
        """Check if this integration is Mollie."""
        await self.fetch_related("module")
        return self.module and self.module.identifier == "payment_mollie"

    async def _mollie_request(self, method: str, path: str, **kwargs) -> dict:
        """Make authenticated Mollie API request."""
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {self.mollie_api_key}"
        headers.setdefault("Content-Type", "application/json")

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.request(
                method,
                f"{MOLLIE_API_URL}{path}",
                headers=headers,
                **kwargs,
            )
            response.raise_for_status()
            return response.json() if response.content else {}

    async def enable_integration(self):
        """Enable Mollie integration after validating credentials."""
        if await self._is_mollie():
            if not self.mollie_api_key:
                raise UserError("Please enter your Mollie API Key before enabling.")
        await super().enable_integration()

    async def verify_webhook_signature(self, payload: bytes, signature: str, headers: dict = None) -> bool:
        """
        Mollie classic webhooks have no signature.
        Security is ensured by fetching payment status from the API in process_webhook.
        """
        if not await self._is_mollie():
            return await super().verify_webhook_signature(payload, signature, headers)

        # Always accept — Mollie sends only the payment ID, no signature.
        # The real verification happens in process_webhook by fetching the status from Mollie.
        return True

    async def create_payment_session(self, transaction, integration_type: str = "redirect") -> dict:
        """Create Mollie Payment and return redirect URL to hosted checkout."""
        if not await self._is_mollie():
            return await super().create_payment_session(transaction, integration_type)

        if not self.mollie_api_key:
            raise UserError("Mollie API key is not configured.")

        await transaction.fetch_related("currency", "contact")
        currency = transaction.currency.name.upper() if transaction.currency else "EUR"
        # Mollie requires amount as string with exact decimals (e.g. "10.00")
        amount = f"{transaction.amount:.2f}"

        return_url = self._mollie_build_return_url(transaction)
        cancel_url = self._build_cancel_url(transaction)

        # Build webhook URL for this integration
        webhook_base = transaction.return_url
        if webhook_base:
            # Derive base domain from return_url
            from urllib.parse import urlparse

            parsed = urlparse(webhook_base)
            webhook_url = f"{parsed.scheme}://{parsed.netloc}/payment/webhook/{self.id}"
        else:
            webhook_url = None

        payment_data = {
            "amount": {
                "currency": currency,
                "value": amount,
            },
            "description": f"Payment {transaction.reference}",
            "redirectUrl": return_url,
            "metadata": {
                "transaction_ref": transaction.reference,
                "transaction_id": str(transaction.id),
            },
        }

        if webhook_url:
            payment_data["webhookUrl"] = webhook_url
        if cancel_url:
            payment_data["cancelUrl"] = cancel_url

        # Add customer email if available
        if transaction.contact:
            await transaction.contact.fetch_related()
            if transaction.contact.email:
                payment_data["billingEmail"] = transaction.contact.email

        result = await self._mollie_request(
            "POST",
            "/payments",
            json=payment_data,
        )

        # Store Mollie payment ID as gateway reference
        transaction.gateway_reference = result["id"]
        await transaction.save()

        # Get checkout URL from _links
        redirect_url = result.get("_links", {}).get("checkout", {}).get("href")
        if not redirect_url:
            raise UserError("Mollie did not return a checkout URL.")

        return {
            "integration_type": "redirect",
            "redirect_url": redirect_url,
        }

    def _mollie_build_return_url(self, transaction) -> str:
        """Build return URL with transaction reference."""
        base_url = transaction.return_url
        if not base_url:
            return ""
        separator = "&" if "?" in base_url else "?"
        return f"{base_url}{separator}txn={transaction.reference}"

    def _build_cancel_url(self, transaction) -> str:
        """Build cancel URL with transaction reference."""
        base_url = transaction.cancel_url
        if not base_url:
            return ""
        separator = "&" if "?" in base_url else "?"
        return f"{base_url}{separator}txn={transaction.reference}"

    async def process_webhook(self, event_type: str, payload: dict) -> dict:
        """
        Process Mollie webhook.

        Mollie sends only the payment ID (id=tr_xxx) as form data.
        We fetch the actual payment status from the Mollie API.
        """
        if not await self._is_mollie():
            return await super().process_webhook(event_type, payload)

        payment_id = payload.get("id")
        if not payment_id:
            logger.warning("Mollie webhook received without payment ID")
            return {"status": "pending", "transaction_reference": None}

        # Fetch the real payment status from Mollie
        try:
            payment = await self._mollie_request("GET", f"/payments/{payment_id}")
        except httpx.HTTPStatusError as e:
            logger.error(f"Failed to fetch Mollie payment {payment_id}: {e.response.text}")
            return {"status": "pending", "transaction_reference": payment_id}

        mollie_status = payment.get("status")

        # Map Mollie statuses to transaction status
        status_map = {
            "paid": "captured",
            "authorized": "authorized",
            "failed": "failed",
            "canceled": "cancelled",
            "expired": "cancelled",
            "pending": "pending",
            "open": "pending",
        }

        status = status_map.get(mollie_status, "pending")

        # Extract payment method details
        payment_method_details = None
        payment_method_type = payment.get("method")

        if payment_method_type:
            payment_method_details = {
                "method": payment_method_type,
            }
            details = payment.get("details", {})
            if details:
                # Card details
                if details.get("cardNumber"):
                    payment_method_details["last4"] = details["cardNumber"][-4:]
                if details.get("cardHolder"):
                    payment_method_details["card_holder"] = details["cardHolder"]
                # iDEAL/bank details
                if details.get("consumerName"):
                    payment_method_details["consumer_name"] = details["consumerName"]
                if details.get("consumerBic"):
                    payment_method_details["bic"] = details["consumerBic"]

        # Get error message if failed
        error_message = None
        if status == "failed":
            error_message = payment.get("details", {}).get("failureReason")

        return {
            "status": status,
            "transaction_reference": payment_id,
            "gateway_status": mollie_status,
            "error_message": error_message,
            "payment_method_type": payment_method_type,
            "payment_method_details": payment_method_details,
        }

    async def process_return(self, request_data: dict) -> dict:
        """
        Handle return from Mollie checkout.

        Mollie doesn't append any status parameters to the return URL.
        We fetch the payment status from the API using the stored gateway reference.
        """
        if not await self._is_mollie():
            return await super().process_return(request_data)

        # The txn reference is in the URL (we embedded it), but we need the
        # Mollie payment ID to check status. The transaction's gateway_reference
        # has it, but process_return doesn't receive the transaction directly.
        # Return pending and let the webhook handle the final status update.
        # The return page will show a processing state until webhook confirms.
        return {"status": "pending"}

    async def refund_transaction(self, transaction, amount: float = None) -> dict:
        """Process Mollie refund."""
        if not await self._is_mollie():
            return await super().refund_transaction(transaction, amount)

        if not self.mollie_api_key:
            raise UserError("Mollie API key is not configured.")

        try:
            payment_id = transaction.gateway_reference

            # Build refund body
            refund_data = {}
            if amount:
                await transaction.fetch_related("currency")
                currency = transaction.currency.name.upper() if transaction.currency else "EUR"
                refund_data["amount"] = {
                    "currency": currency,
                    "value": f"{amount:.2f}",
                }

            result = await self._mollie_request(
                "POST",
                f"/payments/{payment_id}/refunds",
                json=refund_data,
            )

            return {
                "success": True,
                "refund_reference": result.get("id"),
            }

        except httpx.HTTPStatusError as e:
            return {
                "success": False,
                "error_message": f"Mollie refund failed: {e.response.text}",
            }
        except Exception as e:
            return {
                "success": False,
                "error_message": str(e),
            }

    async def get_client_config(self) -> dict:
        """Get client-side configuration (not used - redirect only)."""
        if not await self._is_mollie():
            return await super().get_client_config()

        return {}
