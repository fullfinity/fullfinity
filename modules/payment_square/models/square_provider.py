# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

import asyncio
import base64
import hashlib
import hmac
import httpx
import logging
import uuid
from decimal import Decimal, ROUND_HALF_UP

logger = logging.getLogger(__name__)

SQUARE_SANDBOX_URL = "https://connect.squareupsandbox.com"
SQUARE_LIVE_URL = "https://connect.squareup.com"

# Every request names the API version it was written against
# (developer.squareup.com/docs/build-basics/versioning-overview). Without it Square uses the
# version the APPLICATION was pinned to in the Developer Console — something each merchant
# set up differently, and that changes the defaults a payment link is created with. Bump
# deliberately, after reading the changelog.
SQUARE_API_VERSION = "2026-11-18"

# Square's Money.amount is in the currency's smallest denomination (ISO 4217).
_SQUARE_ZERO_DECIMAL = frozenset({
    "BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "UYI",
    "VND", "VUV", "XAF", "XOF", "XPF",
})
_SQUARE_THREE_DECIMAL = frozenset({"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"})

# Square caps a refund's idempotency key at 45 characters.
_SQUARE_REFUND_KEY_MAX = 45


def _square_exponent(currency: str) -> int:
    code = (currency or "").upper()
    if code in _SQUARE_ZERO_DECIMAL:
        return 0
    if code in _SQUARE_THREE_DECIMAL:
        return 3
    return 2


def _square_minor(amount, currency: str) -> int:
    """`amount` (major units) as Square's smallest-denomination integer for `currency`.
    An amount with more precision than the currency has is refused, never rounded."""
    code = (currency or "").upper()
    exponent = _square_exponent(code)
    exact = Decimal(str(amount or 0)) * (Decimal(10) ** exponent)
    if exact != exact.to_integral_value():
        raise UserError(t("{amount} cannot be charged in {currency} — it has more decimal "
                          "places than the currency does.", amount=amount, currency=code))
    return int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _square_major(minor, currency: str):
    if not isinstance(minor, (int, float)):
        return None
    exponent = _square_exponent(currency)
    return round(minor / (10 ** exponent), exponent)


def _square_error_text(error: httpx.HTTPError) -> str:
    """Square's reason for refusing (its `errors[].detail`) — never the raw JSON body."""
    if isinstance(error, httpx.TimeoutException):
        return t("Square did not respond in time. Check the payment in your Square "
                 "Dashboard before trying again.")
    response = error.response if isinstance(error, httpx.HTTPStatusError) else None
    if response is None:
        return t("Square could not be reached.")
    try:
        body = response.json() or {}
    except ValueError:
        body = {}
    errors = (body.get("errors") if isinstance(body, dict) else None) or [{}]
    reason = (errors[0] or {}).get("detail")
    return reason or t("Square refused the request (HTTP {status}).", status=response.status_code)


def _square_idempotency_key(*parts) -> str:
    """A key derived from what the operation IS, so a retry repeats it rather than doing it
    again. Hashed when the readable form would exceed Square's 45-character limit."""
    key = "-".join(str(p) for p in parts)
    if len(key) <= _SQUARE_REFUND_KEY_MAX:
        return key
    return hashlib.sha256(key.encode()).hexdigest()[:_SQUARE_REFUND_KEY_MAX]

# How long to wait for the customer to pay on the Square terminal.
_TERMINAL_POLL_INTERVAL_S = 1.0
_TERMINAL_POLL_ATTEMPTS = 120


class SquareIntegration(Model):
    """Extends Integration with Square-specific fields and methods."""

    __inherit__ = "Integration"

    # Square-specific fields (stored on Integration, company_scoped)
    square_access_token = Encrypted(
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
    square_webhook_signature_key = Encrypted(
        description="Webhook Signature Key",
        hint="From Square Developer Dashboard → Webhooks",
        company_scoped=True,
    )
    square_webhook_url = Char(
        max_length=512,
        description="Webhook URL",
        hint="Leave blank when the Square subscription uses this integration's own Webhook "
        "URL. Fill it in only if Square was given a different address — Square signs the "
        "address it sends to.",
        company_scoped=True,
    )

    async def _is_square(self) -> bool:
        """Check if this integration is Square."""
        await self.fetch_related("module")
        return self.module and self.module.identifier == "payment_square"

    async def _square_base_url(self) -> str:
        """Get Square API base URL based on the integration mode."""
        return await self.api_base_url(SQUARE_SANDBOX_URL, SQUARE_LIVE_URL)

    async def _square_request(self, method: str, path: str, **kwargs) -> dict:
        """Make authenticated Square API request."""
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {self.square_access_token}"
        headers["Square-Version"] = SQUARE_API_VERSION
        headers.setdefault("Content-Type", "application/json")

        base_url = (await self._square_base_url())

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.request(
                method,
                f"{base_url}{path}",
                headers=headers,
                **kwargs,
            )
            response.raise_for_status()
            return response.json() if response.content else {}

    async def webhook_endpoint_configured(self) -> bool:
        """Square events are only accepted with the signature key set."""
        if not await self._is_square():
            return await super().webhook_endpoint_configured()
        return bool(self.square_webhook_signature_key)

    def _square_notification_url(self) -> str:
        """The URL Square signs. It is this integration's own webhook address unless the
        subscription was registered under a different one (a proxy, a custom domain)."""
        return self.square_webhook_url or self.payment_webhook_url or ""

    async def enable_integration(self):
        """Enable Square integration after validating credentials."""
        if await self._is_square():
            if not self.square_access_token:
                raise UserError("Please enter your Square Access Token before enabling.")
            if not self.square_location_id:
                raise UserError("Please enter your Square Location ID before enabling.")
        return await super().enable_integration()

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
            notification_url = self._square_notification_url()
            if not notification_url:
                logger.warning("Square webhook cannot be verified without its notification URL")
                return False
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

    async def create_payment_session(self, transaction, integration_type: str = "Redirect") -> dict:
        """Create Square Payment Link and return redirect URL."""
        if not await self._is_square():
            return await super().create_payment_session(transaction, integration_type)

        if not self.square_access_token:
            raise UserError("Square access token is not configured.")

        await transaction.fetch_related("currency", "contact")
        currency = transaction.currency.name.upper() if transaction.currency else "USD"
        amount_cents = _square_minor(transaction.amount, currency)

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
            "integration_type": "Redirect",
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
            # This refund and how much it returned — a partial refund must not read as the
            # whole payment.
            money = refund.get("amount_money") or {}
            return {
                "status": status,
                "transaction_reference": refund.get("order_id") or refund.get("payment_id"),
                "gateway_status": f"{event_type}:{square_status}",
                "refund_amount": _square_major(money.get("amount"), money.get("currency") or ""),
                "refund_reference": refund.get("id"),
            }

        return {
            "status": "pending",
            "transaction_reference": payload.get("data", {}).get("id"),
            "gateway_status": event_type,
        }

    async def process_return(self, request_data: dict, transaction=None) -> dict:
        """Handle return from Square checkout redirect."""
        if not await self._is_square():
            return await super().process_return(request_data, transaction)

        # The order to read is the one THIS attempt created, stored when its payment link
        # was made. Square appends `orderId` and `transactionId` to the return URL — the
        # browser's copy; reading whatever payment the query named let a genuine $1 payment
        # be recorded against a $5,000 attempt. A presented payment is used only once Square
        # confirms it belongs to the stored order.
        order_id = transaction.gateway_reference if transaction else None
        if not order_id:
            return {"status": "pending"}
        payment_id = request_data.get("transactionId")

        status_map = {
            "COMPLETED": "captured",
            "APPROVED": "captured",
            "PENDING": "pending",
            "CANCELED": "cancelled",
            "FAILED": "failed",
        }
        try:
            if payment_id:
                payment = (await self._square_request("GET", f"/v2/payments/{payment_id}")).get(
                    "payment", {}
                )
                if payment.get("order_id") == order_id:
                    money = payment.get("amount_money") or {}
                    return {
                        "status": status_map.get(payment.get("status", ""), "pending"),
                        "gateway_reference": order_id,
                        "gateway_object": payment.get("order_id"),
                        **self._square_money_held(money),
                        "payment_method_details": {"payment_id": payment.get("id")},
                    }
                logger.warning(
                    "Square return for %s named payment %s of another order; reading the "
                    "stored order %s instead", transaction.reference, payment_id, order_id,
                )

            order = (await self._square_request("GET", f"/v2/orders/{order_id}")).get("order", {})
            return {
                "status": "captured" if order.get("state") == "COMPLETED" else "pending",
                "gateway_reference": order_id,
                "gateway_object": order.get("id"),
                **self._square_money_held(order.get("total_money") or {}),
            }

        except httpx.HTTPStatusError as e:
            logger.error("Square status check failed: %s", _square_error_text(e))
            return {"status": "pending", "gateway_reference": order_id}
        except Exception as e:
            logger.error(f"Square return processing error: {e}")
            return {"status": "pending"}

    def _square_money_held(self, money: dict) -> dict:
        """A Square money object (minor units) as the major-unit amount + currency."""
        return {
            "amount": _square_major(money.get("amount"), money.get("currency")),
            "currency": money.get("currency"),
        }

    async def fetch_transaction_status(self, transaction) -> dict:
        """Read the order's authoritative state from Square.

        `create_payment_session` stores the order id (falling back to the payment-link id),
        so the order is what can be re-read; a link id reports unknown rather than guessing.
        """
        if not await self._is_square():
            return await super().fetch_transaction_status(transaction)

        order_id = transaction.gateway_reference if transaction else None
        if not order_id:
            return {"status": "unknown"}

        try:
            order = (await self._square_request("GET", f"/v2/orders/{order_id}")).get("order", {})
        except Exception as e:
            logger.error("Failed to fetch Square order %s: %s", order_id, e)
            return {"status": "unknown"}

        status_map = {"COMPLETED": "captured", "OPEN": "pending", "CANCELED": "cancelled"}
        return {
            "status": status_map.get(order.get("state"), "pending"),
            "gateway_reference": order_id,
        }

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

            minor = _square_minor(refund_amount, currency)
            refund_data = {
                # One key per refund of the transaction, so a retry after a timeout returns
                # the first refund instead of paying the money back twice, and the next
                # refund — even one of the same amount — is a new one.
                "idempotency_key": _square_idempotency_key(await transaction.refund_idempotency_key()),
                "payment_id": payment_id,
                "amount_money": {
                    "amount": minor,
                    "currency": currency,
                },
            }

            result = await self._square_request(
                "POST",
                "/v2/refunds",
                json=refund_data,
            )

            refund = result.get("refund", {})
            # A 200 can carry a refund Square refused.
            if refund.get("status") in ("REJECTED", "FAILED"):
                return {
                    "success": False,
                    "error_message": t("Square did not complete the refund ({status}).",
                                       status=refund.get("status")),
                }
            return {
                "success": True,
                "refund_reference": refund.get("id"),
            }

        except httpx.HTTPError as e:
            return {
                "success": False,
                "error_message": t("Square refund failed: {reason}", reason=_square_error_text(e)),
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
        amount_cents = _square_minor(Decimal(str(amount or 0)) + Decimal(str(tip or 0)), currency)

        try:
            created = await self._square_request(
                "POST",
                "/v2/terminals/checkouts",
                json={
                    # One checkout per collection attempt (each has its own transaction).
                    "idempotency_key": _square_idempotency_key(transaction.reference, "terminal"),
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
        except httpx.HTTPError as e:
            return {
                "status": "failed",
                "gateway_reference": transaction.gateway_reference or None,
                "error_message": t("Square Terminal error: {reason}", reason=_square_error_text(e)),
            }

        for _ in range(_TERMINAL_POLL_ATTEMPTS):
            try:
                got = await self._square_request("GET", f"/v2/terminals/checkouts/{checkout_id}")
            except httpx.HTTPError as e:
                return {"status": "failed", "gateway_reference": checkout_id,
                        "error_message": t("Square Terminal error: {reason}",
                                           reason=_square_error_text(e))}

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
            except httpx.HTTPError as e:
                logger.warning("Square terminal cancel failed: %s", _square_error_text(e))
        return {"status": "cancelled"}

    async def terminal_list_readers(self) -> list:
        if not await self._is_square():
            return await super().terminal_list_readers()
        data = await self._square_request("GET", "/v2/devices")
        return [
            {"id": d.get("id"), "label": (d.get("attributes", {}) or {}).get("name") or d.get("id"), "status": d.get("status")}
            for d in (data.get("devices") or [])
        ]
