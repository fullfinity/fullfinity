from fullfinity.engine.base import *

import hashlib
import hmac
import httpx
import logging

logger = logging.getLogger(__name__)

RAZORPAY_API_URL = "https://api.razorpay.com"


class RazorpayIntegration(Model):
    """Extends Integration with Razorpay-specific fields and methods."""

    __inherit__ = "Integration"

    # Razorpay-specific fields (stored on Integration, company_scoped)
    razorpay_key_id = Char(
        max_length=255,
        description="Key ID",
        hint="rzp_test_... or rzp_live_...",
        company_scoped=True,
    )
    razorpay_key_secret = Char(
        max_length=255,
        description="Key Secret",
        hint="Shown only once at creation",
        company_scoped=True,
    )
    razorpay_webhook_secret = Char(
        max_length=255,
        description="Webhook Secret",
        hint="From Razorpay Dashboard → Webhooks",
        company_scoped=True,
    )

    async def _is_razorpay(self) -> bool:
        """Check if this integration is Razorpay."""
        await self.fetch_related("module")
        return self.module and self.module.identifier == "payment_razorpay"

    async def _razorpay_request(self, method: str, path: str, **kwargs) -> dict:
        """Make authenticated Razorpay API request (Basic Auth, JSON)."""
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.request(
                method,
                f"{RAZORPAY_API_URL}{path}",
                auth=(self.razorpay_key_id, self.razorpay_key_secret),
                **kwargs,
            )
            response.raise_for_status()
            return response.json() if response.content else {}

    async def enable_integration(self):
        """Enable Razorpay integration after validating credentials."""
        if await self._is_razorpay():
            if not self.razorpay_key_id:
                raise UserError("Please enter your Razorpay Key ID before enabling.")
            if not self.razorpay_key_secret:
                raise UserError("Please enter your Razorpay Key Secret before enabling.")
        await super().enable_integration()

    async def verify_webhook_signature(self, payload: bytes, signature: str, headers: dict = None) -> bool:
        """Verify Razorpay webhook signature using HMAC-SHA256."""
        if not await self._is_razorpay():
            return await super().verify_webhook_signature(payload, signature, headers)

        if not self.razorpay_webhook_secret:
            logger.warning(f"Razorpay integration {self.id} has no webhook secret configured")
            return False

        try:
            expected = hmac.new(
                self.razorpay_webhook_secret.encode(),
                payload,
                hashlib.sha256,
            ).hexdigest()
            return hmac.compare_digest(expected, signature)
        except Exception as e:
            logger.warning(f"Razorpay webhook signature verification failed: {e}")
            return False

    async def create_payment_session(self, transaction, integration_type: str = "redirect") -> dict:
        """Create Razorpay Payment Link and return redirect URL."""
        if not await self._is_razorpay():
            return await super().create_payment_session(transaction, integration_type)

        if not self.razorpay_key_secret:
            raise UserError("Razorpay key secret is not configured.")

        # Dynamic UPI QR (the POS / account-to-account path): a fixed-amount, single-use
        # QR the customer scans in any UPI app; the `qr_code.credited` webhook confirms.
        if integration_type == "QR Code":
            await transaction.fetch_related("currency")
            qr = await self._razorpay_request(
                "POST",
                "/v1/payments/qr_codes",
                json={
                    "type": "upi_qr",
                    "usage": "single_use",
                    "fixed_amount": True,
                    "payment_amount": int(transaction.amount * 100),
                    "description": f"Payment {transaction.reference}",
                    "notes": {
                        "transaction_ref": transaction.reference,
                        "transaction_id": str(transaction.id),
                    },
                },
            )
            # Store the QR id as the gateway reference — the qr_code.credited webhook
            # carries it, so transaction matching works.
            transaction.gateway_reference = qr["id"]
            await transaction.save()
            return {
                "integration_type": "QR Code",
                "qr_data": qr.get("id"),
                "qr_image_url": qr.get("image_url"),
            }

        await transaction.fetch_related("currency", "contact")
        currency = transaction.currency.name.upper() if transaction.currency else "INR"
        amount_subunits = int(transaction.amount * 100)

        return_url = self._razorpay_build_return_url(transaction)

        link_data = {
            "amount": amount_subunits,
            "currency": currency,
            "description": f"Payment {transaction.reference}",
            "reference_id": transaction.reference,
            "callback_url": return_url,
            "callback_method": "get",
            "notify": {"sms": False, "email": False},
            "reminder_enable": False,
            "notes": {
                "transaction_ref": transaction.reference,
                "transaction_id": str(transaction.id),
            },
        }

        # Add customer details if available
        if transaction.contact:
            await transaction.contact.fetch_related()
            customer = {}
            if transaction.contact.email:
                customer["email"] = transaction.contact.email
            if transaction.contact.phone:
                customer["contact"] = transaction.contact.phone
            if transaction.contact.name:
                customer["name"] = transaction.contact.name
            if customer:
                link_data["customer"] = customer

        result = await self._razorpay_request(
            "POST",
            "/v1/payment_links/",
            json=link_data,
        )

        # Store payment link ID as gateway reference
        transaction.gateway_reference = result["id"]
        await transaction.save()

        redirect_url = result.get("short_url")
        if not redirect_url:
            raise UserError("Razorpay did not return a redirect URL.")

        return {
            "integration_type": "redirect",
            "redirect_url": redirect_url,
        }

    def _razorpay_build_return_url(self, transaction) -> str:
        """Build return URL with transaction reference."""
        base_url = transaction.return_url
        if not base_url:
            return ""
        separator = "&" if "?" in base_url else "?"
        return f"{base_url}{separator}txn={transaction.reference}"

    async def process_webhook(self, event_type: str, payload: dict) -> dict:
        """Process Razorpay webhook events."""
        if not await self._is_razorpay():
            return await super().process_webhook(event_type, payload)

        payment_entity = payload.get("payload", {}).get("payment", {}).get("entity", {})

        # Dynamic-QR credit: the customer paid the QR. Match on the QR id (what we
        # stored as gateway_reference), not the payment id; keep the payment id in
        # details for a later refund.
        if event_type == "qr_code.credited":
            qr_entity = payload.get("payload", {}).get("qr_code", {}).get("entity", {})
            return {
                "status": "captured",
                "transaction_reference": qr_entity.get("id"),
                "gateway_status": event_type,
                "payment_method_type": payment_entity.get("method") or "upi",
                "payment_method_details": {
                    "method": payment_entity.get("method") or "upi",
                    "payment_id": payment_entity.get("id"),
                    "vpa": payment_entity.get("vpa"),
                },
            }

        # Map Razorpay events to transaction status
        status_map = {
            "payment.authorized": "authorized",
            "payment.captured": "captured",
            "payment.failed": "failed",
            "order.paid": "captured",
            "refund.processed": "refunded",
            "refund.created": "refunded",
        }

        status = status_map.get(event_type, "pending")

        # Extract payment ID for gateway reference lookup
        payment_id = payment_entity.get("id")

        # Extract payment method details
        payment_method_details = None
        payment_method_type = payment_entity.get("method")

        if payment_method_type:
            payment_method_details = {
                "method": payment_method_type,
                "payment_id": payment_id,
            }
            if payment_method_type == "card":
                card = payment_entity.get("card", {})
                payment_method_details["network"] = card.get("network")
                payment_method_details["last4"] = card.get("last4")
            elif payment_method_type == "upi":
                payment_method_details["vpa"] = payment_entity.get("vpa")

        # Get error message if failed
        error_message = None
        if status == "failed":
            error_desc = payment_entity.get("error_description")
            error_reason = payment_entity.get("error_reason")
            error_message = error_desc or error_reason

        # For refund events, extract from refund entity
        if event_type.startswith("refund."):
            refund_entity = payload.get("payload", {}).get("refund", {}).get("entity", {})
            payment_id = refund_entity.get("payment_id", payment_id)

        return {
            "status": status,
            "transaction_reference": payment_id,
            "gateway_status": event_type,
            "error_message": error_message,
            "payment_method_type": payment_method_type,
            "payment_method_details": payment_method_details,
        }

    async def process_return(self, request_data: dict) -> dict:
        """Handle return from Razorpay Payment Link redirect."""
        if not await self._is_razorpay():
            return await super().process_return(request_data)

        payment_id = request_data.get("razorpay_payment_id")
        link_id = request_data.get("razorpay_payment_link_id")
        reference_id = request_data.get("razorpay_payment_link_reference_id")
        link_status = request_data.get("razorpay_payment_link_status")
        signature = request_data.get("razorpay_signature")

        if not payment_id or not signature:
            return {"status": "pending"}

        # Verify callback signature: HMAC-SHA256 over "link_id|reference_id|status|payment_id"
        message = f"{link_id}|{reference_id}|{link_status}|{payment_id}"
        expected = hmac.new(
            self.razorpay_key_secret.encode(),
            message.encode(),
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(expected, signature):
            logger.warning(f"Razorpay callback signature mismatch for payment {payment_id}")
            return {"status": "failed", "gateway_reference": payment_id}

        status = "captured" if link_status == "paid" else "pending"

        return {
            "status": status,
            "gateway_reference": payment_id,
        }

    async def refund_transaction(self, transaction, amount: float = None) -> dict:
        """Process Razorpay refund."""
        if not await self._is_razorpay():
            return await super().refund_transaction(transaction, amount)

        if not self.razorpay_key_secret:
            raise UserError("Razorpay key secret is not configured.")

        try:
            # gateway_reference should be payment_id (pay_xxx) after capture
            payment_id = transaction.gateway_reference

            # If gateway_reference is a payment link (plink_xxx) or a QR code (qr_xxx),
            # the actual captured payment id lives in payment_method_details.
            if payment_id and payment_id.startswith(("plink_", "qr_")):
                if transaction.payment_method_details and isinstance(transaction.payment_method_details, dict):
                    payment_id = transaction.payment_method_details.get("payment_id")

            if not payment_id or payment_id.startswith(("plink_", "qr_")):
                return {
                    "success": False,
                    "error_message": "Payment ID not available for refund. Payment may not have been captured yet.",
                }

            refund_data = {}
            if amount:
                refund_data["amount"] = int(amount * 100)

            result = await self._razorpay_request(
                "POST",
                f"/v1/payments/{payment_id}/refund",
                json=refund_data,
            )

            return {
                "success": True,
                "refund_reference": result.get("id"),
            }

        except httpx.HTTPStatusError as e:
            return {
                "success": False,
                "error_message": f"Razorpay refund failed: {e.response.text}",
            }
        except Exception as e:
            return {
                "success": False,
                "error_message": str(e),
            }

    async def get_client_config(self) -> dict:
        """Get client-side configuration (not used - redirect only)."""
        if not await self._is_razorpay():
            return await super().get_client_config()

        return {}
