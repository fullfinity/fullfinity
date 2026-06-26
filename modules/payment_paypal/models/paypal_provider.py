from fullfinity.engine.base import *

import httpx
import json
import logging

logger = logging.getLogger(__name__)

# PayPal API base URLs
PAYPAL_SANDBOX_URL = "https://api-m.sandbox.paypal.com"
PAYPAL_LIVE_URL = "https://api-m.paypal.com"


class PaypalIntegration(Model):
    """Extends Integration with PayPal-specific fields and methods."""

    __inherit__ = "Integration"

    # PayPal-specific fields (stored on Integration, company_scoped)
    paypal_client_id = Char(
        max_length=255,
        description="Client ID",
        hint="From PayPal Developer Dashboard",
        company_scoped=True,
    )
    paypal_client_secret = Char(
        max_length=255,
        description="Client Secret",
        hint="From PayPal Developer Dashboard",
        company_scoped=True,
    )
    paypal_webhook_id = Char(
        max_length=255,
        description="Webhook ID",
        hint="From PayPal Developer Dashboard → Webhooks",
        company_scoped=True,
    )

    async def _is_paypal(self) -> bool:
        """Check if this integration is PayPal."""
        await self.fetch_related("module")
        return self.module and self.module.identifier == "payment_paypal"

    def _get_base_url(self) -> str:
        """Get PayPal API base URL based on payment mode."""
        return PAYPAL_SANDBOX_URL if self.payment_state == "Test" else PAYPAL_LIVE_URL

    async def _get_access_token(self) -> str:
        """Get OAuth2 access token using client credentials."""
        base_url = self._get_base_url()
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"{base_url}/v1/oauth2/token",
                auth=(self.paypal_client_id, self.paypal_client_secret),
                data={"grant_type": "client_credentials"},
                headers={"Accept": "application/json"},
            )
            response.raise_for_status()
            return response.json()["access_token"]

    async def _paypal_request(self, method: str, path: str, **kwargs) -> dict:
        """Make authenticated PayPal API request."""
        access_token = await self._get_access_token()
        base_url = self._get_base_url()

        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {access_token}"
        headers.setdefault("Content-Type", "application/json")

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.request(
                method,
                f"{base_url}{path}",
                headers=headers,
                **kwargs,
            )
            response.raise_for_status()
            return response.json() if response.content else {}

    async def enable_integration(self):
        """Enable PayPal integration after validating credentials."""
        if await self._is_paypal():
            if not self.paypal_client_id:
                raise UserError("Please enter your PayPal Client ID before enabling.")
            if not self.paypal_client_secret:
                raise UserError("Please enter your PayPal Client Secret before enabling.")
        await super().enable_integration()

    async def verify_webhook_signature(self, payload: bytes, signature: str, headers: dict = None) -> bool:
        """Verify PayPal webhook signature using the verification API."""
        if not await self._is_paypal():
            return await super().verify_webhook_signature(payload, signature, headers)

        if not self.paypal_webhook_id:
            logger.warning(f"PayPal integration {self.id} has no webhook ID configured")
            return False

        if not headers:
            logger.warning(f"PayPal webhook verification requires request headers")
            return False

        try:
            webhook_event = json.loads(payload)

            result = await self._paypal_request(
                "POST",
                "/v1/notifications/verify-webhook-signature",
                json={
                    "transmission_id": headers.get("paypal-transmission-id", ""),
                    "transmission_time": headers.get("paypal-transmission-time", ""),
                    "cert_url": headers.get("paypal-cert-url", ""),
                    "auth_algo": headers.get("paypal-auth-algo", ""),
                    "transmission_sig": headers.get("paypal-transmission-sig", ""),
                    "webhook_id": self.paypal_webhook_id,
                    "webhook_event": webhook_event,
                },
            )
            return result.get("verification_status") == "SUCCESS"

        except Exception as e:
            logger.warning(f"PayPal webhook signature verification failed: {e}")
            return False

    async def create_payment_session(self, transaction, integration_type: str = "redirect") -> dict:
        """Create PayPal Order and return redirect URL to PayPal checkout."""
        if not await self._is_paypal():
            return await super().create_payment_session(transaction, integration_type)

        if not self.paypal_client_secret:
            raise UserError("PayPal client secret is not configured.")

        await transaction.fetch_related("currency", "contact")
        currency = transaction.currency.name.upper() if transaction.currency else "USD"
        amount = str(transaction.amount)

        return_url = self._paypal_build_return_url(transaction, "success")
        cancel_url = self._paypal_build_return_url(transaction, "cancel")

        order_data = {
            "intent": "CAPTURE",
            "purchase_units": [
                {
                    "reference_id": transaction.reference,
                    "amount": {
                        "currency_code": currency,
                        "value": amount,
                    },
                }
            ],
            "payment_source": {
                "paypal": {
                    "experience_context": {
                        "return_url": return_url,
                        "cancel_url": cancel_url,
                        "user_action": "PAY_NOW",
                        "payment_method_preference": "IMMEDIATE_PAYMENT_REQUIRED",
                    }
                }
            },
        }

        result = await self._paypal_request(
            "POST",
            "/v2/checkout/orders",
            json=order_data,
            headers={"Prefer": "return=minimal"},
        )

        # Store the PayPal order ID as gateway reference
        order_id = result.get("id")
        transaction.gateway_reference = order_id
        await transaction.save()

        # Find the redirect URL from the response links
        redirect_url = None
        for link in result.get("links", []):
            if link.get("rel") in ("approve", "payer-action"):
                redirect_url = link.get("href")
                break

        if not redirect_url:
            raise UserError("PayPal did not return a redirect URL.")

        return {
            "integration_type": "redirect",
            "redirect_url": redirect_url,
        }

    def _paypal_build_return_url(self, transaction, status: str) -> str:
        """Build return URL with transaction reference."""
        base_url = transaction.return_url if status == "success" else transaction.cancel_url
        if not base_url:
            return ""
        separator = "&" if "?" in base_url else "?"
        return f"{base_url}{separator}txn={transaction.reference}"

    async def process_webhook(self, event_type: str, payload: dict) -> dict:
        """Process PayPal webhook events."""
        if not await self._is_paypal():
            return await super().process_webhook(event_type, payload)

        resource = payload.get("resource", {})

        # Map PayPal events to transaction status
        status_map = {
            "PAYMENT.CAPTURE.COMPLETED": "captured",
            "PAYMENT.CAPTURE.PENDING": "pending",
            "PAYMENT.CAPTURE.DENIED": "failed",
            "PAYMENT.CAPTURE.REFUNDED": "refunded",
            "PAYMENT.CAPTURE.REVERSED": "refunded",
            "CHECKOUT.ORDER.COMPLETED": "captured",
            "CHECKOUT.ORDER.APPROVED": "pending",
        }

        status = status_map.get(event_type, "pending")

        # Extract gateway reference - use order_id to match our stored reference
        transaction_reference = resource.get("supplementary_data", {}).get("related_ids", {}).get(
            "order_id"
        ) or resource.get("id")

        # Extract payer and capture details
        payment_method_details = None
        payer = payload.get("payer", {}) or resource.get("payer", {})
        capture_id = resource.get("id") if event_type.startswith("PAYMENT.CAPTURE") else None

        if payer or capture_id:
            payment_method_details = {}
            if payer.get("email_address"):
                payment_method_details["payer_email"] = payer["email_address"]
            if payer.get("payer_id"):
                payment_method_details["payer_id"] = payer["payer_id"]
            if capture_id:
                payment_method_details["capture_id"] = capture_id

        # Get error message if failed
        error_message = None
        if status == "failed":
            error_message = resource.get("status_details", {}).get("reason")

        return {
            "status": status,
            "transaction_reference": transaction_reference,
            "gateway_status": event_type,
            "error_message": error_message,
            "payment_method_type": "paypal",
            "payment_method_details": payment_method_details,
        }

    async def process_return(self, request_data: dict) -> dict:
        """Handle return from PayPal redirect. Capture the approved order."""
        if not await self._is_paypal():
            return await super().process_return(request_data)

        # PayPal appends token (order ID) and PayerID to the return URL
        order_id = request_data.get("token")

        if not order_id:
            return {"status": "pending"}

        try:
            result = await self._paypal_request(
                "POST",
                f"/v2/checkout/orders/{order_id}/capture",
                json={},
                headers={"Prefer": "return=minimal"},
            )

            status = "captured" if result.get("status") == "COMPLETED" else "pending"

            return {
                "status": status,
                "gateway_reference": order_id,
            }

        except httpx.HTTPStatusError as e:
            logger.error(f"PayPal capture failed for order {order_id}: {e.response.text}")
            return {"status": "failed", "gateway_reference": order_id}
        except Exception as e:
            logger.error(f"PayPal capture error for order {order_id}: {e}")
            return {"status": "pending", "gateway_reference": order_id}

    async def refund_transaction(self, transaction, amount: float = None) -> dict:
        """Process PayPal refund."""
        if not await self._is_paypal():
            return await super().refund_transaction(transaction, amount)

        if not self.paypal_client_secret:
            raise UserError("PayPal client secret is not configured.")

        try:
            # Get capture ID from payment_method_details (set by webhook)
            capture_id = None
            if transaction.payment_method_details and isinstance(transaction.payment_method_details, dict):
                capture_id = transaction.payment_method_details.get("capture_id")

            if not capture_id:
                # Retrieve the order to find the capture ID
                order = await self._paypal_request(
                    "GET",
                    f"/v2/checkout/orders/{transaction.gateway_reference}",
                )
                for pu in order.get("purchase_units", []):
                    for capture in pu.get("payments", {}).get("captures", []):
                        capture_id = capture.get("id")
                        break
                    if capture_id:
                        break

            if not capture_id:
                return {
                    "success": False,
                    "error_message": "Could not find PayPal capture ID for refund.",
                }

            # Build refund body (empty for full refund)
            refund_body = {}
            if amount:
                await transaction.fetch_related("currency")
                currency = transaction.currency.name.upper() if transaction.currency else "USD"
                refund_body = {
                    "amount": {
                        "currency_code": currency,
                        "value": str(amount),
                    }
                }

            result = await self._paypal_request(
                "POST",
                f"/v2/payments/captures/{capture_id}/refund",
                json=refund_body,
                headers={"Prefer": "return=minimal"},
            )

            return {
                "success": True,
                "refund_reference": result.get("id"),
            }

        except httpx.HTTPStatusError as e:
            return {
                "success": False,
                "error_message": f"PayPal refund failed: {e.response.text}",
            }
        except Exception as e:
            return {
                "success": False,
                "error_message": str(e),
            }

    async def get_client_config(self) -> dict:
        """Get client-side configuration (not used - redirect only)."""
        if not await self._is_paypal():
            return await super().get_client_config()

        return {}
