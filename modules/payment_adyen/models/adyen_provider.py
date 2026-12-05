# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

import base64
import hashlib
import hmac
import httpx
import json
import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

logger = logging.getLogger(__name__)

# Cloud device API (in-person, card-present, cloud-routed Terminal API). The older
# terminal-api-* hosts still answer but get no further development, and their live host
# served Europe only; the device API has one live host per region.
ADYEN_DEVICE_TEST_URL = "https://device-api-test.adyen.com"
ADYEN_DEVICE_LIVE_URLS = {
    "Europe": "https://device-api-live.adyen.com",
    "United States": "https://device-api-live-us.adyen.com",
    "Australia": "https://device-api-live-au.adyen.com",
    "East Asia": "https://device-api-live-nea.adyen.com",
}

# Checkout API (online payments / payment links / refunds). Live has no shared host: every
# merchant calls `https://{prefix}-checkout-live.adyenpayments.com/checkout`, the prefix
# being shown in their live Customer Area (Developers → API URLs).
ADYEN_CHECKOUT_TEST_URL = "https://checkout-test.adyen.com"
ADYEN_CHECKOUT_LIVE_URL = "https://{prefix}-checkout-live.adyenpayments.com/checkout"
ADYEN_CHECKOUT_API_VERSION = "v72"

# Adyen's minor units (docs.adyen.com/development-resources/currency-codes). The table on
# that page is authoritative and differs from ISO 4217: CVE and IDR take no decimals, while
# CLP and ISK take two.
_ADYEN_ZERO_DECIMAL = frozenset({
    "CVE", "DJF", "GNF", "IDR", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "VND", "VUV",
    "XAF", "XOF", "XPF",
})
_ADYEN_THREE_DECIMAL = frozenset({"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"})


def _adyen_exponent(currency: str) -> int:
    code = (currency or "").upper()
    if code in _ADYEN_ZERO_DECIMAL:
        return 0
    if code in _ADYEN_THREE_DECIMAL:
        return 3
    return 2


def _adyen_minor(amount, currency: str) -> int:
    """`amount` (major units) as Adyen's minor-unit `value` for `currency`. An amount with
    more precision than Adyen takes for the currency is refused rather than rounded."""
    code = (currency or "").upper()
    exact = Decimal(str(amount or 0)) * (Decimal(10) ** _adyen_exponent(code))
    if exact != exact.to_integral_value():
        raise UserError(t("{amount} cannot be charged in {currency} through Adyen — it has "
                          "more decimal places than Adyen takes for that currency.",
                          amount=amount, currency=code))
    return int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _adyen_major(minor, currency: str):
    if not isinstance(minor, (int, float)):
        return None
    exponent = _adyen_exponent(currency)
    return round(minor / (10 ** exponent), exponent)


def _adyen_psp_reference(reference: str) -> str:
    """The PSP reference inside a stored reference. A Terminal API payment is identified
    as `tenderReference.pspReference`; the Checkout API refunds by the part after the dot."""
    return (reference or "").rsplit(".", 1)[-1]


def _adyen_error_text(error: httpx.HTTPError) -> str:
    """Adyen's reason for refusing (its `message`) — never the raw response body."""
    if isinstance(error, httpx.TimeoutException):
        return t("Adyen did not respond in time. Check the payment in your Adyen Customer "
                 "Area before trying again.")
    response = error.response if isinstance(error, httpx.HTTPStatusError) else None
    if response is None:
        return t("Adyen could not be reached.")
    try:
        body = response.json() or {}
    except ValueError:
        body = {}
    reason = body.get("message") if isinstance(body, dict) else None
    return reason or t("Adyen refused the request (HTTP {status}).", status=response.status_code)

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
    adyen_api_key = Encrypted(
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
    adyen_terminal_api_key = Encrypted(
        description="Terminal API Key",
        hint="X-API-Key used for the Terminal Cloud API (may equal the API Key)",
        company_scoped=True,
    )
    adyen_hmac_key = Encrypted(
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
    adyen_live_url_prefix = Char(
        max_length=255,
        description="Live URL Prefix",
        hint="Live Customer Area → Developers → API URLs → Prefix. Needed in Live mode: "
        "Adyen's live Checkout address is specific to each merchant.",
        company_scoped=True,
    )
    adyen_terminal_region = Selection(
        ["Europe", "United States", "Australia", "East Asia"],
        default="Europe",
        description="Terminal Region",
        hint="The Adyen region your payment terminals are boarded in (Live mode).",
        company_scoped=True,
    )

    async def _is_adyen(self) -> bool:
        """Check if this integration is Adyen."""
        await self.fetch_related("module")
        return self.module and self.module.identifier == "payment_adyen"

    async def _adyen_terminal_base_url(self) -> str:
        """Cloud device API host: the test host, or the live host of the terminals' region."""
        live = ADYEN_DEVICE_LIVE_URLS.get(self.adyen_terminal_region or "Europe",
                                          ADYEN_DEVICE_LIVE_URLS["Europe"])
        return await self.api_base_url(ADYEN_DEVICE_TEST_URL, live)

    async def _adyen_checkout_base_url(self) -> str:
        """Checkout API base: the shared test host, or this merchant's own live host."""
        live = ""
        if self.integration_mode == "Live":
            prefix = (self.adyen_live_url_prefix or "").strip()
            if not prefix:
                raise UserError(t("Enter the Adyen Live URL Prefix before taking live payments. "
                                  "It is shown in the live Customer Area under Developers → "
                                  "API URLs."))
            live = ADYEN_CHECKOUT_LIVE_URL.format(prefix=prefix)
        return await self.api_base_url(ADYEN_CHECKOUT_TEST_URL, live)

    async def _adyen_management_base_url(self) -> str:
        """Get Adyen Management API base URL based on the integration mode."""
        return await self.api_base_url(ADYEN_MANAGEMENT_TEST_URL, ADYEN_MANAGEMENT_LIVE_URL)

    async def _adyen_checkout_request(self, method: str, path: str, idempotency_key: str = None,
                                **kwargs) -> dict:
        """Make an authenticated Adyen Checkout API request. `path` is version-less
        (`/paymentLinks`); the pinned Checkout API version is prefixed here, once.

        `idempotency_key` is sent on calls that move money, so a retry after a timeout
        returns the first attempt's result instead of refunding twice.
        """
        headers = kwargs.pop("headers", {})
        headers["X-API-Key"] = self.adyen_api_key or ""
        headers.setdefault("Content-Type", "application/json")
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        base_url = (await self._adyen_checkout_base_url())

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.request(
                method,
                f"{base_url}/{ADYEN_CHECKOUT_API_VERSION}{path}",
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
            if self.integration_mode == "Live" and not self.adyen_live_url_prefix:
                raise UserError("Please enter your Adyen Live URL Prefix before enabling Live mode.")
        return await super().enable_integration()

    async def webhook_endpoint_configured(self) -> bool:
        """Adyen notifications are only accepted with the HMAC key set — and for a payment
        link they are the one channel that reports the PSP reference a refund needs."""
        if not await self._is_adyen():
            return await super().webhook_endpoint_configured()
        return bool(self.adyen_hmac_key)

    async def verify_webhook_signature(self, payload: bytes, signature: str, headers: dict = None) -> bool:
        """Verify Adyen webhook HMAC signature (HMAC-SHA256 over the notification
        item fields, Base64-encoded, with the HMAC key hex-decoded)."""
        if not await self._is_adyen():
            return await super().verify_webhook_signature(payload, signature, headers)

        if not self.adyen_hmac_key:
            logger.warning(f"Adyen integration {self.id} has no HMAC key configured")
            return False

        try:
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

            # EVERY item must carry its own valid signature: a batch whose first item is
            # genuine must not vouch for the rest.
            for entry in items:
                item = (entry or {}).get("NotificationRequestItem") or {}
                # Each item signs itself under additionalData.hmacSignature; the header
                # argument is only a fallback for an item that carries none.
                expected_sig = (item.get("additionalData") or {}).get("hmacSignature") or signature
                if not expected_sig:
                    logger.warning("Adyen webhook missing hmacSignature")
                    return False
                if not hmac.compare_digest(self._adyen_compute_hmac(item), expected_sig):
                    return False
            return True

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

    async def create_payment_session(self, transaction, integration_type: str = "Redirect") -> dict:
        """Create an Adyen payment link and return its redirect URL."""
        if not await self._is_adyen():
            return await super().create_payment_session(transaction, integration_type)

        if not self.adyen_api_key:
            raise UserError("Adyen API key is not configured.")

        await transaction.fetch_related("currency", "contact")
        currency = transaction.currency.name.upper() if transaction.currency else "USD"
        # Adyen amounts are in the currency's minor unit, per Adyen's own table.
        minor_amount = _adyen_minor(transaction.amount, currency)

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

        result = await self._adyen_checkout_request(
            "POST",
            "/paymentLinks",
            json=link_data,
        )

        # Store the payment link id as gateway reference (used for webhooks).
        transaction.gateway_reference = result.get("id")
        await transaction.save()

        redirect_url = result.get("url")
        if not redirect_url:
            raise UserError("Adyen did not return a checkout URL.")

        return {
            "integration_type": "Redirect",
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
        additional = item.get("additionalData") or {}

        # The webhook route finds the transaction by the reference it STORED — the payment
        # link id (`PL…`) or a terminal transaction id — while Adyen names the payment by
        # our merchant reference. Answering with the merchant reference matched nothing, so
        # every Adyen notification was acknowledged and dropped.
        stored_reference = await self._adyen_stored_reference(
            merchant_reference, additional.get("paymentLinkId"))

        gateway_status = f"{event_code}:{item.get('success')}"

        if event_code == "AUTHORISATION":
            status = "captured" if success else "failed"

            # The PSP reference is what a refund is made against — a payment link's own id
            # is not — so it is kept whenever the payment went through.
            card_summary = additional.get("cardSummary")
            payment_method = item.get("paymentMethod") or additional.get("paymentMethod")
            payment_method_details = None
            if psp_reference or card_summary or payment_method:
                payment_method_details = {
                    "payment_id": psp_reference,
                    "brand": payment_method,
                    "last4": card_summary,
                }

            return {
                "status": status,
                "transaction_reference": stored_reference,
                "gateway_status": gateway_status,
                "error_message": reason if not success else None,
                "payment_method_type": payment_method,
                "payment_method_details": payment_method_details,
            }

        if event_code == "REFUND":
            status = "refunded" if success else "pending"
            # The notification names this refund (its own PSP reference) and how much it
            # returned — a partial refund must not read as the whole payment.
            money = item.get("amount") or {}
            return {
                "status": status,
                "transaction_reference": stored_reference,
                "gateway_status": gateway_status,
                "error_message": reason if not success else None,
                "refund_amount": _adyen_major(money.get("value"), money.get("currency") or ""),
                "refund_reference": psp_reference,
            }

        return {
            "status": "pending",
            "transaction_reference": stored_reference,
            "gateway_status": gateway_status,
        }

    async def _adyen_stored_reference(self, merchant_reference, payment_link_id):
        """The gateway reference this integration stored for the payment Adyen is reporting.

        A payment-link notification names its link (`additionalData.paymentLinkId`), which
        IS the stored reference. Otherwise the merchant reference we sent — our transaction
        reference, on payments and refunds alike — finds the transaction, scoped to this
        integration so another integration's reference cannot be matched.
        """
        if payment_link_id:
            return payment_link_id
        if not merchant_reference:
            return None
        PaymentTransaction = get_model("PaymentTransaction")
        transaction = await PaymentTransaction.filter(
            reference=merchant_reference, integration=self.id).first()
        return transaction.gateway_reference if transaction else None

    async def process_return(self, request_data: dict, transaction=None) -> dict:
        """Handle return from the Adyen checkout redirect."""
        if not await self._is_adyen():
            return await super().process_return(request_data, transaction)

        # The return URL's parameters are customer-supplied and are NOT the answer — this
        # used to map a `resultCode` query param straight to a status, which both trusted
        # the customer and (because the standard redirect sends `redirectResult`, not
        # `resultCode`) fell through to a bare "pending" in practice, leaving the payment
        # unconfirmed unless a webhook happened to be configured. Read the payment link the
        # transaction was created against instead.
        return await self.fetch_transaction_status(transaction)

    async def fetch_transaction_status(self, transaction) -> dict:
        """Read the payment link's authoritative state from Adyen.

        `create_payment_session` stores the payment-link id as the gateway reference, so
        that is what can be re-read. Adyen's Checkout API has no general
        status-by-pspReference lookup, so a transaction whose reference is a psp reference
        (a terminal capture) reports "unknown" and the sweep flags it rather than guessing.
        """
        if not await self._is_adyen():
            return await super().fetch_transaction_status(transaction)

        link_id = transaction.gateway_reference if transaction else None
        if not link_id or not link_id.startswith("PL"):
            return {"status": "unknown"}

        try:
            link = await self._adyen_checkout_request("GET", f"/paymentLinks/{link_id}")
        except Exception as e:
            logger.error(f"Failed to fetch Adyen payment link {link_id}: {e}")
            return {"status": "unknown"}

        # Link statuses: active / expired / completed / paid / paymentPending.
        status_map = {
            "paid": "captured",
            "completed": "captured",
            "expired": "cancelled",
            "active": "pending",
            "paymentPending": "pending",
        }
        # What Adyen holds for this link, for the return's verification: its amount (minor
        # units), currency, our reference and its id.
        money = link.get("amount") or {}
        return {
            "status": status_map.get(link.get("status"), "pending"),
            "gateway_reference": link_id,
            "gateway_object": link.get("id"),
            "merchant_reference": link.get("reference"),
            "amount": _adyen_major(money.get("value"), money.get("currency")),
            "currency": money.get("currency"),
        }

    async def refund_transaction(self, transaction, amount: float = None) -> dict:
        """Process an Adyen refund against the original payment."""
        if not await self._is_adyen():
            return await super().refund_transaction(transaction, amount)

        if not self.adyen_api_key:
            raise UserError("Adyen API key is not configured.")

        # A refund is made against the payment's PSP reference. A payment link stores its
        # own id (`PL…`) as the gateway reference — refunding THAT always failed — so the
        # PSP reference the AUTHORISATION notification reported is used; a terminal payment
        # stores `tenderReference.pspReference`.
        details = transaction.payment_method_details if isinstance(
            transaction.payment_method_details, dict) else {}
        reference = transaction.gateway_reference or ""
        psp_reference = details.get("payment_id") or (
            None if reference.startswith("PL") else _adyen_psp_reference(reference))
        if not psp_reference:
            return {
                "success": False,
                "error_message": t("Adyen has not reported this payment's PSP reference yet, so "
                                   "it cannot be refunded from here. Check that the Adyen "
                                   "webhook is set up, or refund it in the Customer Area."),
            }

        try:
            await transaction.fetch_related("currency")
            currency = transaction.currency.name.upper() if transaction.currency else "USD"
            refund_amount = amount or transaction.amount
            minor = _adyen_minor(refund_amount, currency)

            refund_data = {
                "amount": {
                    "currency": currency,
                    "value": minor,
                },
                "merchantAccount": self.adyen_merchant_account,
                "reference": transaction.reference,
            }

            result = await self._adyen_checkout_request(
                "POST",
                f"/payments/{psp_reference}/refunds",
                json=refund_data,
                # One key per refund of the transaction: a retry returns the first refund,
                # and the next refund — even one of the same amount — is a new one.
                idempotency_key=await transaction.refund_idempotency_key(),
            )

            return {
                "success": True,
                "refund_reference": result.get("pspReference"),
            }

        except httpx.HTTPError as e:
            return {
                "success": False,
                "error_message": t("Adyen refund failed: {reason}", reason=_adyen_error_text(e)),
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

    async def _adyen_terminal_request(self, envelope: dict, device_id: str) -> dict:
        """POST a SaleToPOIRequest nexo envelope to the device's cloud /sync endpoint.
        `device_id` is the terminal's POIID — Adyen requires the two to match."""
        headers = {
            "X-API-Key": self.adyen_terminal_api_key or self.adyen_api_key or "",
            "Content-Type": "application/json",
        }
        base_url = (await self._adyen_terminal_base_url())
        async with httpx.AsyncClient(timeout=_TERMINAL_SYNC_TIMEOUT_S) as client:
            response = await client.post(
                f"{base_url}/v1/merchants/{self.adyen_merchant_account}/devices/{device_id}/sync",
                headers=headers,
                json=envelope,
            )
            response.raise_for_status()
            return response.json() if response.content else {}

    @staticmethod
    def _adyen_service_id() -> str:
        """A short unique ServiceID for the nexo message (max 10 chars)."""
        return uuid.uuid4().hex[:10]

    async def terminal_collect(self, transaction, reader_reference, amount, tip=0.0) -> dict:
        if not await self._is_adyen():
            return await super().terminal_collect(transaction, reader_reference, amount, tip)

        await transaction.fetch_related("currency")
        currency = transaction.currency.name.upper() if transaction.currency else "USD"
        # nexo amounts are decimal major units, at the currency's own precision.
        requested = Decimal(str(amount or 0)) + Decimal(str(tip or 0))
        requested_amount = _adyen_major(_adyen_minor(requested, currency), currency)
        timestamp = datetime.now(timezone.utc).isoformat()

        envelope = {
            "SaleToPOIRequest": {
                "MessageHeader": {
                    "ProtocolVersion": "3.0",
                    "MessageClass": "Service",
                    "MessageCategory": "Payment",
                    "MessageType": "Request",
                    "SaleID": transaction.reference,
                    "ServiceID": self._adyen_service_id(),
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
            result = await self._adyen_terminal_request(envelope, reader_reference)
        except httpx.HTTPError as e:
            return {
                "status": "failed",
                "gateway_reference": None,
                "payment_method_details": None,
                "error_message": t("Adyen Terminal error: {reason}", reason=_adyen_error_text(e)),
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
            if masked_pan or brand or gateway_reference:
                payment_method_details = {
                    "brand": brand,
                    "last4": masked_pan[-4:] if masked_pan else None,
                    # What a later refund is made against.
                    "payment_id": _adyen_psp_reference(gateway_reference) or None,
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
                    "ServiceID": self._adyen_service_id(),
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
            await self._adyen_terminal_request(envelope, reader_reference)
        except httpx.HTTPError as e:
            logger.warning("Adyen terminal cancel failed: %s", _adyen_error_text(e))
        return {"status": "cancelled"}

    async def terminal_list_readers(self) -> list:
        if not await self._is_adyen():
            return await super().terminal_list_readers()

        # Adyen lists terminals via the Management API.
        headers = {"X-API-Key": self.adyen_api_key or ""}
        base_url = (await self._adyen_management_base_url())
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
