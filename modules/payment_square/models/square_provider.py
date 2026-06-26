from fullfinity.engine.base import *

import asyncio
import base64
import hashlib
import hmac
import httpx
import logging
import uuid

logger = logging.getLogger(__name__)

SQUARE_SANDBOX_URL = "https://connect.squareupsandbox.com"
SQUARE_LIVE_URL = "https://connect.squareup.com"

# How long to wait for the customer to pay on the Square terminal.
_TERMINAL_POLL_INTERVAL_S = 1.0
_TERMINAL_POLL_ATTEMPTS = 120


class SquareIntegration(Model):
    """Extends Integration with Square-specific fields and methods."""

    __inherit__ = "Integration"

    # Square-specific fields (stored on Integration, company_scoped)
    square_access_token = Char(
        max_length=255,
        description="Access Token",
        hint="From Square Developer Dashboard",
        company_scoped=True,
    )
    square_location_id = Char(
        max_length=255,
        description="Location ID",
        hint="From Square Developer Dashboard → Locations",
        company_scoped=True,
    )
    square_webhook_signature_key = Char(
        max_length=255,
        description="Webhook Signature Key",
        hint="From Square Developer Dashboard → Webhooks",
        company_scoped=True,
    )
    square_webhook_url = Char(
        max_length=512,
        description="Webhook URL",
        hint="Your webhook endpoint URL as configured in Square Dashboard",
        company_scoped=True,
    )

    async def _is_square(self) -> bool:
        """Check if this integration is Square."""
        await self.fetch_related("module")
        return self.module and self.module.identifier == "payment_square"

    def _get_base_url(self) -> str:
        """Get Square API base URL based on payment mode."""
        return SQUARE_SANDBOX_URL if self.payment_state == "Test" else SQUARE_LIVE_URL

    async def _square_request(self, method: str, path: str, **kwargs) -> dict:
        """Make authenticated Square API request."""
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {self.square_access_token}"
        headers.setdefault("Content-Type", "application/json")

        base_url = self._get_base_url()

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
        """Enable Square integration after validating credentials."""
        if await self._is_square():
            if not self.square_access_token:
                raise UserError("Please enter your Square Access Token before enabling.")
            if not self.square_location_id:
                raise UserError("Please enter your Square Location ID before enabling.")
        await super().enable_integration()

    async def verify_webhook_signature(self, payload: bytes, signature: str, headers: dict = None) -> bool:
        """Verify Square webhook signature using HMAC-SHA256 (Base64-encoded)."""
        if not await self._is_square():
            return await super().verify_webhook_signature(payload, signature, headers)

        if not self.square_webhook_signature_key:
            logger.warning(f"Square integration {self.id} has no webhook signature key configured")
            return False

        # Square uses x-square-hmacsha256-signature header
        sig_header = ""
        if headers:
            sig_header = headers.get("x-square-hmacsha256-signature", "")
        if not sig_header:
            sig_header = signature

        if not sig_header:
            logger.warning("Square webhook missing signature header")
            return False

        try:
            # Square signature is HMAC-SHA256 over (notification_url + raw_body), Base64-encoded
            notification_url = self.square_webhook_url or ""
            message = notification_url.encode() + payload

            computed = hmac.new(
                self.square_webhook_signature_key.encode(),
                message,
                hashlib.sha256,
            ).digest()
            computed_b64 = base64.b64encode(computed)

            return hmac.compare_digest(computed_b64, sig_header.encode())

        except Exception as e:
            logger.warning(f"Square webhook signature verification failed: {e}")
            return False

    async def create_payment_session(self, transaction, integration_type: str = "redirect") -> dict:
        """Create Square Payment Link and return redirect URL."""
        if not await self._is_square():
            return await super().create_payment_session(transaction, integration_type)

        if not self.square_access_token:
            raise UserError("Square access token is not configured.")

        await transaction.fetch_related("currency", "contact")
        currency = transaction.currency.name.upper() if transaction.currency else "USD"
        amount_cents = int(transaction.amount * 100)

        return_url = self._square_build_return_url(transaction)

        link_data = {
            "idempotency_key": str(uuid.uuid4()),
            "quick_pay": {
                "name": f"Payment {transaction.reference}",
                "price_money": {
                    "amount": amount_cents,
                    "currency": currency,
                },
                "location_id": self.square_location_id,
            },
            "checkout_options": {
                "redirect_url": return_url,
            },
            "payment_note": transaction.reference,
        }

        # Add pre-populated buyer info if available
        if transaction.contact:
            await transaction.contact.fetch_related()
            pre_populated = {}
            if transaction.contact.email:
                pre_populated["buyer_email"] = transaction.contact.email
            if pre_populated:
                link_data["pre_populated_data"] = pre_populated

        result = await self._square_request(
            "POST",
            "/v2/online-checkout/payment-links",
            json=link_data,
        )

        payment_link = result.get("payment_link", {})
        order_id = payment_link.get("order_id")

        # Store order_id as gateway reference (used for status lookup and webhooks)
        transaction.gateway_reference = order_id or payment_link.get("id")
        await transaction.save()

        redirect_url = payment_link.get("url") or payment_link.get("long_url")
        if not redirect_url:
            raise UserError("Square did not return a checkout URL.")

        return {
            "integration_type": "redirect",
            "redirect_url": redirect_url,
        }

    def _square_build_return_url(self, transaction) -> str:
        """Build return URL with transaction reference."""
        base_url = transaction.return_url
        if not base_url:
            return ""
        separator = "&" if "?" in base_url else "?"
        return f"{base_url}{separator}txn={transaction.reference}"

    async def process_webhook(self, event_type: str, payload: dict) -> dict:
        """Process Square webhook events."""
        if not await self._is_square():
            return await super().process_webhook(event_type, payload)

        data_obj = payload.get("data", {}).get("object", {})

        # Square nests the object under its type key (e.g. data.object.payment)
        payment = data_obj.get("payment", {})
        refund = data_obj.get("refund", {})

        # Map Square events to transaction status
        if event_type in ("payment.created", "payment.updated"):
            square_status = payment.get("status", "")
            status_map = {
                "COMPLETED": "captured",
                "APPROVED": "authorized",
                "PENDING": "pending",
                "CANCELED": "cancelled",
                "FAILED": "failed",
            }
            status = status_map.get(square_status, "pending")
            transaction_reference = payment.get("order_id") or payment.get("id")

            # Extract payment method details
            payment_method_details = None
            payment_method_type = payment.get("source_type")
            card_details = payment.get("card_details", {})

            if card_details:
                card = card_details.get("card", {})
                payment_method_details = {
                    "payment_id": payment.get("id"),
                    "brand": card.get("card_brand"),
                    "last4": card.get("last_4"),
                    "exp_month": card.get("exp_month"),
                    "exp_year": card.get("exp_year"),
                }

            error_message = None
            if status == "failed":
                error_message = (
                    card_details.get("errors", [{}])[0].get("detail") if card_details.get("errors") else None
                )

            return {
                "status": status,
                "transaction_reference": transaction_reference,
                "gateway_status": f"{event_type}:{square_status}",
                "error_message": error_message,
                "payment_method_type": payment_method_type,
                "payment_method_details": payment_method_details,
            }

        elif event_type in ("refund.created", "refund.updated"):
            square_status = refund.get("status", "")
            status = "refunded" if square_status == "COMPLETED" else "pending"
            return {
                "status": status,
                "transaction_reference": refund.get("order_id") or refund.get("payment_id"),
                "gateway_status": f"{event_type}:{square_status}",
            }

        return {
            "status": "pending",
            "transaction_reference": payload.get("data", {}).get("id"),
            "gateway_status": event_type,
        }

    async def process_return(self, request_data: dict) -> dict:
        """Handle return from Square checkout redirect."""
        if not await self._is_square():
            return await super().process_return(request_data)

        # Square appends orderId and transactionId to return URL
        order_id = request_data.get("orderId")
        transaction_id = request_data.get("transactionId")

        if not order_id and not transaction_id:
            return {"status": "pending"}

        try:
            # Check payment status via the order
            if transaction_id:
                payment = await self._square_request(
                    "GET",
                    f"/v2/payments/{transaction_id}",
                )
                payment_obj = payment.get("payment", {})
                square_status = payment_obj.get("status", "")

                status_map = {
                    "COMPLETED": "captured",
                    "APPROVED": "captured",
                    "PENDING": "pending",
                    "CANCELED": "cancelled",
                    "FAILED": "failed",
                }

                return {
                    "status": status_map.get(square_status, "pending"),
                    "gateway_reference": order_id or transaction_id,
                }

            # Fallback: check order status
            if order_id:
                order = await self._square_request(
                    "GET",
                    f"/v2/orders/{order_id}",
                )
                order_obj = order.get("order", {})
                order_state = order_obj.get("state", "")

                return {
                    "status": "captured" if order_state == "COMPLETED" else "pending",
                    "gateway_reference": order_id,
                }

        except httpx.HTTPStatusError as e:
            logger.error(f"Square status check failed: {e.response.text}")
            return {"status": "pending", "gateway_reference": order_id or transaction_id}
        except Exception as e:
            logger.error(f"Square return processing error: {e}")
            return {"status": "pending"}

        return {"status": "pending"}

    async def refund_transaction(self, transaction, amount: float = None) -> dict:
        """Process Square refund."""
        if not await self._is_square():
            return await super().refund_transaction(transaction, amount)

        if not self.square_access_token:
            raise UserError("Square access token is not configured.")

        try:
            # Need payment_id for refund. Try payment_method_details first (set by webhook).
            payment_id = None
            if transaction.payment_method_details and isinstance(transaction.payment_method_details, dict):
                payment_id = transaction.payment_method_details.get("payment_id")

            if not payment_id:
                # Retrieve order to find the payment (tender)
                order_id = transaction.gateway_reference
                order = await self._square_request("GET", f"/v2/orders/{order_id}")
                tenders = order.get("order", {}).get("tenders", [])
                if tenders:
                    payment_id = tenders[0].get("payment_id") or tenders[0].get("id")

            if not payment_id:
                return {
                    "success": False,
                    "error_message": "Could not find Square payment ID for refund.",
                }

            await transaction.fetch_related("currency")
            currency = transaction.currency.name.upper() if transaction.currency else "USD"
            refund_amount = amount or transaction.amount

            refund_data = {
                "idempotency_key": str(uuid.uuid4()),
                "payment_id": payment_id,
                "amount_money": {
                    "amount": int(refund_amount * 100),
                    "currency": currency,
                },
            }

            result = await self._square_request(
                "POST",
                "/v2/refunds",
                json=refund_data,
            )

            refund = result.get("refund", {})
            return {
                "success": True,
                "refund_reference": refund.get("id"),
            }

        except httpx.HTTPStatusError as e:
            return {
                "success": False,
                "error_message": f"Square refund failed: {e.response.text}",
            }
        except Exception as e:
            return {
                "success": False,
                "error_message": str(e),
            }

    async def get_client_config(self) -> dict:
        """Get client-side configuration (not used - redirect only)."""
        if not await self._is_square():
            return await super().get_client_config()

        return {}

    # --- Square Terminal (card-present, cloud-routed) ---
    # `reader_reference` is a paired Square device id. We create a Terminal Checkout on
    # that device; Square pushes the prompt to it; we poll the checkout until it
    # completes. No IoT box — the device is internet-connected.

    async def supports_terminal(self) -> bool:
        # Cooperative override (mirrors terminal_collect): only claim for a Square
        # integration, else defer up the chain so other providers' overrides still apply.
        if await self._is_square():
            return True
        return await super().supports_terminal()

    async def terminal_collect(self, transaction, reader_reference, amount, tip=0.0) -> dict:
        if not await self._is_square():
            return await super().terminal_collect(transaction, reader_reference, amount, tip)

        await transaction.fetch_related("currency")
        currency = transaction.currency.name.upper() if transaction.currency else "USD"
        amount_cents = int(round((float(amount or 0) + float(tip or 0)) * 100))

        try:
            created = await self._square_request(
                "POST",
                "/v2/terminals/checkouts",
                json={
                    "idempotency_key": str(uuid.uuid4()),
                    "checkout": {
                        "amount_money": {"amount": amount_cents, "currency": currency},
                        "device_options": {"device_id": reader_reference},
                        "reference_id": transaction.reference,
                        "note": f"Payment {transaction.reference}",
                    },
                },
            )
            checkout_id = created.get("checkout", {}).get("id")
            transaction.gateway_reference = checkout_id
            await transaction.save()
        except httpx.HTTPStatusError as e:
            return {
                "status": "failed",
                "gateway_reference": locals().get("checkout_id"),
                "error_message": f"Square Terminal error: {e.response.text}",
            }

        for _ in range(_TERMINAL_POLL_ATTEMPTS):
            try:
                got = await self._square_request("GET", f"/v2/terminals/checkouts/{checkout_id}")
            except httpx.HTTPStatusError as e:
                return {"status": "failed", "gateway_reference": checkout_id, "error_message": e.response.text}

            checkout = got.get("checkout", {})
            status = checkout.get("status")
            if status == "COMPLETED":
                details = {}
                payment_ids = checkout.get("payment_ids") or []
                if payment_ids:
                    details["payment_id"] = payment_ids[0]
                    try:
                        pay = await self._square_request("GET", f"/v2/payments/{payment_ids[0]}")
                        card = (pay.get("payment", {}).get("card_details", {}) or {}).get("card", {})
                        details["brand"] = card.get("card_brand")
                        details["last4"] = card.get("last_4")
                    except httpx.HTTPStatusError:
                        pass
                return {
                    "status": "captured",
                    "gateway_reference": checkout_id,
                    "payment_method_details": details or None,
                    "error_message": None,
                }
            if status in ("CANCELED", "CANCEL_REQUESTED"):
                return {
                    "status": "failed",
                    "gateway_reference": checkout_id,
                    "error_message": checkout.get("cancel_reason") or "Checkout was cancelled.",
                }
            await asyncio.sleep(_TERMINAL_POLL_INTERVAL_S)

        return {
            "status": "failed",
            "gateway_reference": checkout_id,
            "error_message": "Timed out waiting for payment on the Square terminal.",
        }

    async def terminal_cancel(self, reader_reference, transaction=None) -> dict:
        if not await self._is_square():
            return await super().terminal_cancel(reader_reference, transaction)
        # Square cancels the in-flight checkout (its id is the transaction's gateway ref).
        checkout_id = transaction.gateway_reference if transaction else None
        if checkout_id:
            try:
                await self._square_request("POST", f"/v2/terminals/checkouts/{checkout_id}/cancel")
            except httpx.HTTPStatusError as e:
                logger.warning("Square terminal cancel failed: %s", e.response.text)
        return {"status": "cancelled"}

    async def terminal_list_readers(self) -> list:
        if not await self._is_square():
            return await super().terminal_list_readers()
        data = await self._square_request("GET", "/v2/devices")
        return [
            {"id": d.get("id"), "label": (d.get("attributes", {}) or {}).get("name") or d.get("id"), "status": d.get("status")}
            for d in (data.get("devices") or [])
        ]
