# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

import httpx
import json
import logging
from decimal import Decimal, ROUND_HALF_UP

logger = logging.getLogger(__name__)

# PayPal API base URLs
PAYPAL_SANDBOX_URL = "https://api-m.sandbox.paypal.com"
PAYPAL_LIVE_URL = "https://api-m.paypal.com"

# The currencies PayPal accepts (developer.paypal.com/reference/currency-codes). HUF, JPY
# and TWD take no decimals at all; there is no three-decimal currency on the list.
_PAYPAL_CURRENCIES = frozenset({
    "AUD", "BRL", "CAD", "CNY", "CZK", "DKK", "EUR", "HKD", "HUF", "ILS", "JPY", "MYR",
    "MXN", "TWD", "NZD", "NOK", "PHP", "PLN", "GBP", "SGD", "SEK", "CHF", "THB", "USD",
})
_PAYPAL_ZERO_DECIMAL = frozenset({"HUF", "JPY", "TWD"})


def _paypal_value(amount, currency: str) -> str:
    """`amount` as the decimal string PayPal's `value` takes for `currency`.

    `str(float)` is not that: 0.1 + 0.2 prints with seventeen digits and PayPal refuses it,
    and "1000.0" in JPY is a decimal PayPal does not accept. An amount PayPal cannot charge
    exactly is refused here rather than rounded — a rounded charge would not match the
    document it pays.
    """
    code = (currency or "").upper()
    if code not in _PAYPAL_CURRENCIES:
        raise UserError(t("PayPal does not accept payments in {currency}.", currency=code))
    exact = Decimal(str(amount or 0))
    if code in _PAYPAL_ZERO_DECIMAL:
        if exact != exact.to_integral_value():
            raise UserError(t("PayPal charges {currency} in whole units only, and {amount} has "
                              "a fraction.", currency=code, amount=amount))
        return str(exact.quantize(Decimal(1)))
    return str(exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _paypal_major(value, currency: str) -> float:
    """A PayPal `value` string as a float at PayPal's own decimals for `currency` (its
    table, not ISO's: HUF and TWD are whole units at PayPal)."""
    places = 0 if (currency or "").upper() in _PAYPAL_ZERO_DECIMAL else 2
    return round(float(value), places)


def _paypal_error_text(error: httpx.HTTPError) -> str:
    """PayPal's reason for refusing, from its error body — never the raw JSON."""
    if isinstance(error, httpx.TimeoutException):
        return t("PayPal did not respond in time. Check the payment in your PayPal account "
                 "before trying again.")
    response = error.response if isinstance(error, httpx.HTTPStatusError) else None
    if response is None:
        return t("PayPal could not be reached.")
    try:
        body = response.json() or {}
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    details = body.get("details") or [{}]
    reason = (details[0] or {}).get("description") or body.get("message")
    return reason or t("PayPal refused the request (HTTP {status}).", status=response.status_code)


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
    paypal_client_secret = Encrypted(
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

    async def _paypal_base_url(self) -> str:
        """Get PayPal API base URL based on the integration mode."""
        return await self.api_base_url(PAYPAL_SANDBOX_URL, PAYPAL_LIVE_URL)

    async def _get_access_token(self) -> str:
        """Get OAuth2 access token using client credentials."""
        base_url = (await self._paypal_base_url())
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"{base_url}/v1/oauth2/token",
                auth=(self.paypal_client_id, self.paypal_client_secret),
                data={"grant_type": "client_credentials"},
                headers={"Accept": "application/json"},
            )
            response.raise_for_status()
            return response.json()["access_token"]

    async def _paypal_request(self, method: str, path: str, request_id: str = None,
                              **kwargs) -> dict:
        """Make authenticated PayPal API request.

        `request_id` is sent as `PayPal-Request-Id` on calls that move money, so a retry
        after a timeout gets the first attempt's result rather than a second capture or
        refund.
        """
        access_token = await self._get_access_token()
        base_url = (await self._paypal_base_url())

        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {access_token}"
        headers.setdefault("Content-Type", "application/json")
        if request_id:
            headers["PayPal-Request-Id"] = request_id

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
        """PayPal events are only accepted when the Webhook ID is set — it is what the
        verification call checks a delivery against, and without it every event is refused."""
        if not await self._is_paypal():
            return await super().webhook_endpoint_configured()
        return bool(self.paypal_webhook_id)

    async def enable_integration(self):
        """Enable PayPal integration after validating credentials."""
        if await self._is_paypal():
            if not self.paypal_client_id:
                raise UserError("Please enter your PayPal Client ID before enabling.")
            if not self.paypal_client_secret:
                raise UserError("Please enter your PayPal Client Secret before enabling.")
        return await super().enable_integration()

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

        lowered = {str(k).lower(): v for k, v in headers.items()}
        transmission = {
            "transmission_id": lowered.get("paypal-transmission-id", ""),
            "transmission_time": lowered.get("paypal-transmission-time", ""),
            "cert_url": lowered.get("paypal-cert-url", ""),
            "auth_algo": lowered.get("paypal-auth-algo", ""),
            "transmission_sig": lowered.get("paypal-transmission-sig", ""),
        }
        if not all(transmission.values()):
            logger.warning("PayPal webhook is missing its transmission headers")
            return False

        try:
            # The event must reach PayPal exactly as it was delivered: re-serialising the
            # parsed JSON can reorder or re-escape it, and PayPal then reports FAILURE for
            # a genuine delivery. So the raw bytes are spliced into the request body.
            json.loads(payload)  # refuse a body that is not JSON before asking PayPal
            envelope = json.dumps({**transmission, "webhook_id": self.paypal_webhook_id})
            body = envelope[:-1].encode() + b', "webhook_event": ' + bytes(payload) + b"}"

            result = await self._paypal_request(
                "POST",
                "/v1/notifications/verify-webhook-signature",
                content=body,
            )
            return result.get("verification_status") == "SUCCESS"

        except Exception as e:
            logger.warning(f"PayPal webhook signature verification failed: {e}")
            return False

    async def create_payment_session(self, transaction, integration_type: str = "Redirect") -> dict:
        """Create PayPal Order and return redirect URL to PayPal checkout."""
        if not await self._is_paypal():
            return await super().create_payment_session(transaction, integration_type)

        if not self.paypal_client_secret:
            raise UserError("PayPal client secret is not configured.")

        await transaction.fetch_related("currency", "contact")
        currency = transaction.currency.name.upper() if transaction.currency else "USD"
        amount = _paypal_value(transaction.amount, currency)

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
            "integration_type": "Redirect",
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
        # A refund or reversal event's resource is the REFUND, not the capture: its id is
        # not the capture a later refund is made against, and it says nothing new about the
        # payer — so it leaves the stored details as they are.
        is_refund = status == "refunded"
        capture_id = resource.get("id") if event_type.startswith("PAYMENT.CAPTURE") and not is_refund else None

        if (payer or capture_id) and not is_refund:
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

        # A refund or reversal event's resource is the refund itself: what it returned, and
        # its id — a partial refund must not read as the whole payment.
        refund_amount = refund_reference = None
        if status == "refunded":
            money = resource.get("amount") or {}
            if money.get("value") is not None:
                refund_amount = _paypal_major(money["value"], money.get("currency_code"))
            refund_reference = resource.get("id")

        return {
            "status": status,
            "transaction_reference": transaction_reference,
            "gateway_status": event_type,
            "error_message": error_message,
            "payment_method_type": "paypal",
            "payment_method_details": payment_method_details,
            "refund_amount": refund_amount,
            "refund_reference": refund_reference,
        }

    async def process_return(self, request_data: dict, transaction=None) -> dict:
        """Handle return from PayPal redirect. Capture the approved order."""
        if not await self._is_paypal():
            return await super().process_return(request_data, transaction)

        # PayPal appends `token` (an order id) to the return URL — the browser's copy. The
        # order to capture is the one THIS attempt created, stored when it was made:
        # capturing whatever order the query named let a genuine $1 order be captured and
        # recorded against a $5,000 attempt.
        order_id = transaction.gateway_reference if transaction else None
        if not order_id:
            return {"status": "pending"}
        presented = request_data.get("token")
        if presented and presented != order_id:
            logger.warning(
                "PayPal return for %s named order %s; capturing the stored %s instead",
                transaction.reference, presented, order_id,
            )

        try:
            # `representation`, not `minimal`: the purchase unit's reference and the
            # captured amount are what the return is verified against.
            result = await self._paypal_request(
                "POST",
                f"/v2/checkout/orders/{order_id}/capture",
                json={},
                headers={"Prefer": "return=representation"},
                # A reload of the return page, or a retry after a timeout, replays the
                # first capture instead of attempting a second one.
                request_id=f"{order_id}-capture",
            )
        except httpx.HTTPStatusError as e:
            if e.response is not None and e.response.status_code == 422:
                # ORDER_ALREADY_CAPTURED (a reload of the return page) and friends: read the
                # order as it stands rather than calling a captured payment failed.
                try:
                    order = await self._paypal_request("GET", f"/v2/checkout/orders/{order_id}")
                except Exception as read_error:
                    logger.error(f"PayPal order {order_id} could not be read: {read_error}")
                    return {"status": "pending", "gateway_reference": order_id}
                return self._paypal_map_order(order, order_id)
            logger.error("PayPal capture failed for order %s: %s", order_id, _paypal_error_text(e))
            return {"status": "failed", "gateway_reference": order_id,
                    "error_message": _paypal_error_text(e)}
        except Exception as e:
            logger.error(f"PayPal capture error for order {order_id}: {e}")
            return {"status": "pending", "gateway_reference": order_id}

        return self._paypal_map_order(result, order_id)

    _PAYPAL_ORDER_STATUS = {
        "COMPLETED": "captured",
        "APPROVED": "pending",
        "CREATED": "pending",
        "SAVED": "pending",
        "PAYER_ACTION_REQUIRED": "pending",
        "VOIDED": "cancelled",
    }

    def _paypal_held(self, order: dict) -> dict:
        """What PayPal holds for this order: our reference on the purchase unit, the order
        id, and the CAPTURED amount (falling back to the unit's amount before capture)."""
        unit = (order.get("purchase_units") or [{}])[0] or {}
        captures = (unit.get("payments") or {}).get("captures") or []
        completed = [c for c in captures if c.get("status") == "COMPLETED"]
        money = (completed[0].get("amount") if completed else None) or unit.get("amount") or {}
        value = money.get("value")
        held = {
            "amount": _paypal_major(value, money.get("currency_code")) if value not in (None, "") else None,
            "currency": money.get("currency_code"),
            "merchant_reference": unit.get("reference_id"),
            "gateway_object": order.get("id"),
        }
        if completed and completed[0].get("id"):
            held["payment_method_details"] = {"capture_id": completed[0]["id"]}
        return held

    def _paypal_map_order(self, order: dict, order_id: str) -> dict:
        status = self._PAYPAL_ORDER_STATUS.get(order.get("status"), "pending")
        return {"status": status, "gateway_reference": order_id, **self._paypal_held(order)}

    async def fetch_transaction_status(self, transaction) -> dict:
        """Read the order's authoritative state from PayPal."""
        if not await self._is_paypal():
            return await super().fetch_transaction_status(transaction)

        order_id = transaction.gateway_reference if transaction else None
        if not order_id:
            return {"status": "unknown"}

        try:
            order = await self._paypal_request("GET", f"/v2/checkout/orders/{order_id}")
        except Exception as e:
            logger.error(f"Failed to fetch PayPal order {order_id}: {e}")
            return {"status": "unknown"}

        # APPROVED means the customer authorised but the capture never ran (their browser
        # died before the return). Report it as pending, NOT captured, and deliberately do
        # not capture from a background sweep — moving money is the merchant's call, and
        # the sweep's report is what surfaces it to them.
        return self._paypal_map_order(order, order_id)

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
                        "value": _paypal_value(amount, currency),
                    }
                }

            result = await self._paypal_request(
                "POST",
                f"/v2/payments/captures/{capture_id}/refund",
                json=refund_body,
                headers={"Prefer": "return=representation"},
                # One key per refund of the transaction: a retry returns the first refund,
                # and the next refund — even one of the same amount — is a new one.
                request_id=await transaction.refund_idempotency_key(),
            )

            # A 2xx can still carry a refund PayPal did not make.
            if result.get("status") in ("CANCELLED", "FAILED"):
                return {
                    "success": False,
                    "error_message": t("PayPal did not complete the refund ({status}).",
                                       status=result.get("status")),
                }
            return {
                "success": True,
                "refund_reference": result.get("id"),
            }

        except httpx.HTTPError as e:
            return {
                "success": False,
                "error_message": t("PayPal refund failed: {reason}", reason=_paypal_error_text(e)),
            }

    async def get_client_config(self) -> dict:
        """Get client-side configuration (not used - redirect only)."""
        if not await self._is_paypal():
            return await super().get_client_config()

        return {}
