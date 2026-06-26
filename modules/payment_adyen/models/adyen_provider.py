from fullfinity.engine.base import *

import base64
import hashlib
import hmac
import httpx
import logging
import uuid
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# Terminal Cloud API (in-person, card-present, cloud-routed)
ADYEN_TERMINAL_TEST_URL = "https://terminal-api-test.adyen.com"
ADYEN_TERMINAL_LIVE_URL = "https://terminal-api-live.adyen.com"

# Checkout API (online payments / payment links / refunds)
ADYEN_CHECKOUT_TEST_URL = "https://checkout-test.adyen.com"
ADYEN_CHECKOUT_LIVE_URL = "https://checkout-live.adyen.com"

# Management API (terminal inventory listing)
ADYEN_MANAGEMENT_TEST_URL = "https://management-test.adyen.com"
ADYEN_MANAGEMENT_LIVE_URL = "https://management-live.adyen.com"

# Adyen's /sync Terminal endpoint blocks until the shopper finishes on the
# reader, so we give the HTTP call a generous timeout.
_TERMINAL_SYNC_TIMEOUT_S = 130.0


class AdyenIntegration(Model):
    """Extends Integration with Adyen-specific fields and methods."""

    __inherit__ = "Integration"

    # Adyen-specific fields (stored on Integration, company_scoped)
    adyen_api_key = Char(
        max_length=512,
        description="API Key",
        hint="X-API-Key from the Adyen Customer Area → API credentials",
        company_scoped=True,
    )
    adyen_merchant_account = Char(
        max_length=255,
        description="Merchant Account",
        hint="From the Adyen Customer Area",
        company_scoped=True,
    )
    adyen_terminal_api_key = Char(
        max_length=512,
        description="Terminal API Key",
        hint="X-API-Key used for the Terminal Cloud API (may equal the API Key)",
        company_scoped=True,
    )
    adyen_hmac_key = Char(
        max_length=512,
        description="Webhook HMAC Key",
        hint="HMAC key from the Adyen Customer Area → Webhooks (hex-encoded)",
        company_scoped=True,
    )
    adyen_client_key = Char(
        max_length=255,
        description="Client Key",
        hint="From the Adyen Customer Area → API credentials (optional)",
        company_scoped=True,
    )

    async def _is_adyen(self) -> bool:
        """Check if this integration is Adyen."""
        await self.fetch_related("module")
        return self.module and self.module.identifier == "payment_adyen"

    def _get_terminal_base_url(self) -> str:
        """Get Adyen Terminal Cloud API base URL based on payment mode."""
        return ADYEN_TERMINAL_TEST_URL if self.payment_state == "Test" else ADYEN_TERMINAL_LIVE_URL

    def _get_checkout_base_url(self) -> str:
        """Get Adyen Checkout API base URL based on payment mode."""
        return ADYEN_CHECKOUT_TEST_URL if self.payment_state == "Test" else ADYEN_CHECKOUT_LIVE_URL

    def _get_management_base_url(self) -> str:
        """Get Adyen Management API base URL based on payment mode."""
        return ADYEN_MANAGEMENT_TEST_URL if self.payment_state == "Test" else ADYEN_MANAGEMENT_LIVE_URL

    async def _checkout_request(self, method: str, path: str, **kwargs) -> dict:
        """Make an authenticated Adyen Checkout API request."""
        headers = kwargs.pop("headers", {})
        headers["X-API-Key"] = self.adyen_api_key or ""
        headers.setdefault("Content-Type", "application/json")

        base_url = self._get_checkout_base_url()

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
        """Enable Adyen integration after validating credentials."""
        if await self._is_adyen():
            if not self.adyen_api_key:
                raise UserError("Please enter your Adyen API Key before enabling.")
            if not self.adyen_merchant_account:
                raise UserError("Please enter your Adyen Merchant Account before enabling.")
        await super().enable_integration()

    async def verify_webhook_signature(self, payload: bytes, signature: str, headers: dict = None) -> bool:
        """Verify Adyen webhook HMAC signature (HMAC-SHA256 over the notification
        item fields, Base64-encoded, with the HMAC key hex-decoded)."""
        if not await self._is_adyen():
            return await super().verify_webhook_signature(payload, signature, headers)

        if not self.adyen_hmac_key:
            logger.warning(f"Adyen integration {self.id} has no HMAC key configured")
            return False

        try:
            import json

            data = payload
            if isinstance(payload, (bytes, bytearray)):
                data = json.loads(payload.decode())
            elif isinstance(payload, str):
                data = json.loads(payload)

            # Adyen sends notificationItems[].NotificationRequestItem
            items = (data or {}).get("notificationItems") or []
            if not items:
                logger.warning("Adyen webhook has no notificationItems to verify")
                return False

            item = items[0].get("NotificationRequestItem", {})

            # The signature lives under additionalData.hmacSignature unless explicitly
            # provided via the signature argument.
            expected_sig = signature
            if not expected_sig:
                expected_sig = (item.get("additionalData") or {}).get("hmacSignature", "")
            if not expected_sig:
                logger.warning("Adyen webhook missing hmacSignature")
                return False

            computed_b64 = self._adyen_compute_hmac(item)
            return hmac.compare_digest(computed_b64, expected_sig)

        except Exception as e:
            logger.warning(f"Adyen webhook signature verification failed: {e}")
            return False

    def _adyen_compute_hmac(self, item: dict) -> str:
        """Compute the Adyen HMAC-SHA256 signature for a NotificationRequestItem.

        Adyen builds the signing string by concatenating a fixed-order list of
        fields with ':', escaping literal ':' and '\\' in each value. The HMAC key
        is hex-decoded, the digest Base64-encoded.
        """
        amount = item.get("amount", {}) or {}

        def esc(value) -> str:
            text = "" if value is None else str(value)
            return text.replace("\\", "\\\\").replace(":", "\\:")

        fields = [
            item.get("pspReference"),
            item.get("originalReference"),
            item.get("merchantAccountCode"),
            item.get("merchantReference"),
            amount.get("value"),
            amount.get("currency"),
            item.get("eventCode"),
            item.get("success"),
        ]
        signing_string = ":".join(esc(f) for f in fields)

        key_bytes = bytes.fromhex(self.adyen_hmac_key)
        digest = hmac.new(key_bytes, signing_string.encode("utf-8"), hashlib.sha256).digest()
        return base64.b64encode(digest).decode()

    async def create_payment_session(self, transaction, integration_type: str = "redirect") -> dict:
        """Create an Adyen payment link and return its redirect URL."""
        if not await self._is_adyen():
            return await super().create_payment_session(transaction, integration_type)

        if not self.adyen_api_key:
            raise UserError("Adyen API key is not configured.")

        await transaction.fetch_related("currency", "contact")
        currency = transaction.currency.name.upper() if transaction.currency else "USD"
        # Adyen amounts are in minor units (e.g. cents).
        minor_amount = int(round(transaction.amount * 100))

        return_url = self._adyen_build_return_url(transaction)

        link_data = {
            "amount": {
                "currency": currency,
                "value": minor_amount,
            },
            "reference": transaction.reference,
            "merchantAccount": self.adyen_merchant_account,
            "returnUrl": return_url,
        }

        result = await self._checkout_request(
            "POST",
            "/v71/paymentLinks",
            json=link_data,
        )

        # Store the payment link id as gateway reference (used for webhooks).
        transaction.gateway_reference = result.get("id")
        await transaction.save()

        redirect_url = result.get("url")
        if not redirect_url:
            raise UserError("Adyen did not return a checkout URL.")

        return {
            "integration_type": "redirect",
            "redirect_url": redirect_url,
        }

    def _adyen_build_return_url(self, transaction) -> str:
        """Build return URL with transaction reference."""
        base_url = transaction.return_url
        if not base_url:
            return ""
        separator = "&" if "?" in base_url else "?"
        return f"{base_url}{separator}txn={transaction.reference}"

    async def process_webhook(self, event_type: str, payload: dict) -> dict:
        """Process Adyen webhook notifications.

        Adyen sends notificationItems[].NotificationRequestItem with eventCode
        (AUTHORISATION/REFUND), success ("true"/"false"), pspReference and
        merchantReference.
        """
        if not await self._is_adyen():
            return await super().process_webhook(event_type, payload)

        items = (payload or {}).get("notificationItems") or []
        item = items[0].get("NotificationRequestItem", {}) if items else {}

        event_code = item.get("eventCode") or event_type
        success = str(item.get("success", "")).lower() == "true"
        psp_reference = item.get("pspReference")
        merchant_reference = item.get("merchantReference")
        reason = item.get("reason")

        gateway_status = f"{event_code}:{item.get('success')}"

        if event_code == "AUTHORISATION":
            status = "captured" if success else "failed"

            # Extract card details when present.
            payment_method_details = None
            additional = item.get("additionalData") or {}
            card_summary = additional.get("cardSummary")
            payment_method = item.get("paymentMethod") or additional.get("paymentMethod")
            if card_summary or payment_method:
                payment_method_details = {
                    "payment_id": psp_reference,
                    "brand": payment_method,
                    "last4": card_summary,
                }

            return {
                "status": status,
                "transaction_reference": merchant_reference,
                "gateway_status": gateway_status,
                "error_message": reason if not success else None,
                "payment_method_type": payment_method,
                "payment_method_details": payment_method_details,
            }

        if event_code == "REFUND":
            status = "refunded" if success else "pending"
            return {
                "status": status,
                "transaction_reference": merchant_reference,
                "gateway_status": gateway_status,
                "error_message": reason if not success else None,
            }

        return {
            "status": "pending",
            "transaction_reference": merchant_reference,
            "gateway_status": gateway_status,
        }

    async def process_return(self, request_data: dict) -> dict:
        """Handle return from the Adyen checkout redirect."""
        if not await self._is_adyen():
            return await super().process_return(request_data)

        # Adyen appends a redirectResult / resultCode to the return URL. Authoritative
        # status arrives via webhook, so the return is treated as pending here.
        result_code = request_data.get("resultCode")
        status_map = {
            "Authorised": "captured",
            "Pending": "pending",
            "Received": "pending",
            "Cancelled": "cancelled",
            "Refused": "failed",
            "Error": "failed",
        }
        if result_code:
            return {"status": status_map.get(result_code, "pending")}
        return {"status": "pending"}

    async def refund_transaction(self, transaction, amount: float = None) -> dict:
        """Process an Adyen refund against the original payment."""
        if not await self._is_adyen():
            return await super().refund_transaction(transaction, amount)

        if not self.adyen_api_key:
            raise UserError("Adyen API key is not configured.")

        psp_reference = transaction.gateway_reference
        if not psp_reference:
            return {
                "success": False,
                "error_message": "Could not find Adyen payment reference for refund.",
            }

        try:
            await transaction.fetch_related("currency")
            currency = transaction.currency.name.upper() if transaction.currency else "USD"
            refund_amount = amount or transaction.amount

            refund_data = {
                "amount": {
                    "currency": currency,
                    "value": int(round(refund_amount * 100)),
                },
                "merchantAccount": self.adyen_merchant_account,
                "reference": transaction.reference,
            }

            result = await self._checkout_request(
                "POST",
                f"/v71/payments/{psp_reference}/refunds",
                json=refund_data,
            )

            return {
                "success": True,
                "refund_reference": result.get("pspReference"),
            }

        except httpx.HTTPStatusError as e:
            return {
                "success": False,
                "error_message": f"Adyen refund failed: {e.response.text}",
            }
        except Exception as e:
            return {
                "success": False,
                "error_message": str(e),
            }

    async def get_client_config(self) -> dict:
        """Get client-side configuration (not used - redirect only)."""
        if not await self._is_adyen():
            return await super().get_client_config()

        return {}

    # --- Adyen Terminal (card-present, cloud-routed via Terminal Cloud API) ---
    # `reader_reference` is the Adyen POIID (terminal id, e.g. "V400m-xxxxxxxxx").
    # We POST a nexo SaleToPOIRequest envelope to {terminal_base}/sync, which blocks
    # until the shopper finishes on the reader, then returns the result.

    async def supports_terminal(self) -> bool:
        # Cooperative override: claim terminal support only for an Adyen integration,
        # otherwise defer up the __inherit__ chain (like terminal_collect below). A bare
        # `return self._is_adyen()` would shadow every other provider's override when more
        # than one payment provider is installed, answering for non-Adyen integrations too.
        if await self._is_adyen():
            return True
        return await super().supports_terminal()

    async def _terminal_request(self, envelope: dict) -> dict:
        """POST a SaleToPOIRequest nexo envelope to the Terminal Cloud /sync endpoint."""
        headers = {
            "X-API-Key": self.adyen_terminal_api_key or self.adyen_api_key or "",
            "Content-Type": "application/json",
        }
        base_url = self._get_terminal_base_url()
        async with httpx.AsyncClient(timeout=_TERMINAL_SYNC_TIMEOUT_S) as client:
            response = await client.post(
                f"{base_url}/sync",
                headers=headers,
                json=envelope,
            )
            response.raise_for_status()
            return response.json() if response.content else {}

    @staticmethod
    def _service_id() -> str:
        """A short unique ServiceID for the nexo message (max 10 chars)."""
        return uuid.uuid4().hex[:10]

    async def terminal_collect(self, transaction, reader_reference, amount, tip=0.0) -> dict:
        if not await self._is_adyen():
            return await super().terminal_collect(transaction, reader_reference, amount, tip)

        await transaction.fetch_related("currency")
        currency = transaction.currency.name.upper() if transaction.currency else "USD"
        requested_amount = float(amount or 0) + float(tip or 0)
        timestamp = datetime.now(timezone.utc).isoformat()

        envelope = {
            "SaleToPOIRequest": {
                "MessageHeader": {
                    "ProtocolVersion": "3.0",
                    "MessageClass": "Service",
                    "MessageCategory": "Payment",
                    "MessageType": "Request",
                    "SaleID": transaction.reference,
                    "ServiceID": self._service_id(),
                    "POIID": reader_reference,
                },
                "PaymentRequest": {
                    "SaleData": {
                        "SaleTransactionID": {
                            "TransactionID": transaction.reference,
                            "TimeStamp": timestamp,
                        },
                    },
                    "PaymentTransaction": {
                        "AmountsReq": {
                            "Currency": currency,
                            "RequestedAmount": requested_amount,
                        },
                    },
                },
            }
        }

        try:
            result = await self._terminal_request(envelope)
        except httpx.HTTPStatusError as e:
            return {
                "status": "failed",
                "gateway_reference": None,
                "payment_method_details": None,
                "error_message": f"Adyen Terminal error: {e.response.text}",
            }
        except Exception as e:
            return {
                "status": "failed",
                "gateway_reference": None,
                "payment_method_details": None,
                "error_message": str(e),
            }

        payment_response = (result.get("SaleToPOIResponse", {}) or {}).get("PaymentResponse", {}) or {}
        response_block = payment_response.get("Response", {}) or {}
        outcome = response_block.get("Result")

        # Gateway reference from the POI transaction id.
        poi_data = payment_response.get("POIData", {}) or {}
        poi_txn = poi_data.get("POITransactionID", {}) or {}
        gateway_reference = poi_txn.get("TransactionID")

        if outcome == "Success":
            # Pull card brand/last4 when present.
            payment_method_details = None
            payment_result = payment_response.get("PaymentResult", {}) or {}
            instrument = payment_result.get("PaymentInstrumentData", {}) or {}
            card_data = instrument.get("CardData", {}) or {}
            masked_pan = card_data.get("MaskedPan")
            brand = card_data.get("PaymentBrand")
            if masked_pan or brand:
                last4 = masked_pan[-4:] if masked_pan else None
                payment_method_details = {
                    "brand": brand,
                    "last4": last4,
                }
            return {
                "status": "captured",
                "gateway_reference": gateway_reference,
                "payment_method_details": payment_method_details,
                "error_message": None,
            }

        # Failure: surface AdditionalResponse / ErrorCondition.
        error_message = (
            response_block.get("AdditionalResponse")
            or response_block.get("ErrorCondition")
            or "Adyen Terminal payment failed."
        )
        return {
            "status": "failed",
            "gateway_reference": gateway_reference,
            "payment_method_details": None,
            "error_message": error_message,
        }

    async def terminal_cancel(self, reader_reference, transaction=None) -> dict:
        if not await self._is_adyen():
            return await super().terminal_cancel(reader_reference, transaction)

        envelope = {
            "SaleToPOIRequest": {
                "MessageHeader": {
                    "ProtocolVersion": "3.0",
                    "MessageClass": "Service",
                    "MessageCategory": "Abort",
                    "MessageType": "Request",
                    "SaleID": transaction.reference if transaction else "abort",
                    "ServiceID": self._service_id(),
                    "POIID": reader_reference,
                },
                "AbortRequest": {
                    "AbortReason": "MerchantAbort",
                    "MessageReference": {
                        "MessageCategory": "Payment",
                        "SaleID": transaction.reference if transaction else "abort",
                    },
                },
            }
        }
        try:
            await self._terminal_request(envelope)
        except Exception as e:
            logger.warning("Adyen terminal cancel failed: %s", e)
        return {"status": "cancelled"}

    async def terminal_list_readers(self) -> list:
        if not await self._is_adyen():
            return await super().terminal_list_readers()

        # Adyen lists terminals via the Management API.
        headers = {"X-API-Key": self.adyen_api_key or ""}
        base_url = self._get_management_base_url()
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{base_url}/v3/terminals",
                headers=headers,
            )
            response.raise_for_status()
            data = response.json() if response.content else {}

        # Management API returns {"data": [{"id", "model", "serialNumber", ...}]}.
        # Status shape is best-effort; Adyen reports assignment/connectivity nested.
        terminals = data.get("data") or []
        return [
            {
                "id": t.get("id"),
                "label": t.get("id"),
                "status": (t.get("connectivity") or {}).get("status") or t.get("status"),
            }
            for t in terminals
        ]
