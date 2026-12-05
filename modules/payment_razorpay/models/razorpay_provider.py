# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import from_minor_units, money_digits, to_minor_units

import hashlib
import hmac
import httpx
import logging
import re

logger = logging.getLogger(__name__)

RAZORPAY_API_URL = "https://api.razorpay.com"


def _to_minor(amount, currency) -> int:
    """An amount in Razorpay's smallest currency sub-unit.

    Paise for INR, the yen itself for JPY (no conversion), fils for KWD. Razorpay takes a
    three-decimal currency in thousandths but requires the LAST digit to be 0 (99.990 KWD is
    `99990`; 99.991 is refused by its payment guidelines), so such an amount is accepted
    only when it is a whole number of hundredths — rounding it would charge a different
    amount than the document asks for, which the return's amount check then rejects."""
    # Razorpay's sub-unit is the currency's own minor unit (ISO decimals: 2 for INR, 0 for
    # JPY/KRW/ISK, 3 for KWD/BHD/OMR/JOD/TND) — exactly what the currency's rounding says.
    minor = to_minor_units(amount, currency)
    if money_digits(currency) == 3 and minor % 10:
        raise UserError(t(
            "Razorpay only accepts {currency} amounts in steps of 0.010, so {amount} cannot be charged.",
            currency=currency.name if currency else "", amount=f"{float(amount):.3f}",
        ))
    return minor


def _to_major(minor, currency):
    """A Razorpay minor-unit amount back in the major unit, or None when absent."""
    if not isinstance(minor, (int, float)):
        return None
    return from_minor_units(minor, currency)


def _razorpay_error(error: httpx.HTTPStatusError) -> str:
    """Razorpay's own explanation (`error.description`), never the raw body."""
    try:
        body = error.response.json()
    except ValueError:
        body = {}
    detail = ((body.get("error") or {}).get("description") if isinstance(body, dict) else None)
    return (detail or t("Razorpay answered HTTP {status}.", status=error.response.status_code))[:200]


# Webhook events → our status. Anything not listed is "unhandled", which leaves the
# transaction's state alone — defaulting an unknown event to "pending" would knock a
# captured payment back to Pending.
_EVENT_STATUS = {
    "payment.authorized": "authorized",
    "payment.captured": "captured",
    "payment.failed": "failed",
    "order.paid": "captured",
    "payment_link.paid": "captured",
    "payment_link.cancelled": "cancelled",
    "payment_link.expired": "cancelled",
}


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
    razorpay_key_secret = Encrypted(
        description="Key Secret",
        hint="Shown only once at creation",
        company_scoped=True,
    )
    razorpay_webhook_secret = Encrypted(
        description="Webhook Secret",
        hint="From Razorpay Dashboard → Webhooks",
        company_scoped=True,
    )

    async def _is_razorpay(self) -> bool:
        """Check if this integration is Razorpay."""
        await self.fetch_related("module")
        return self.module and self.module.identifier == "payment_razorpay"

    async def _razorpay_base_url(self) -> str:
        # One published host for both networks — the key id decides which. Routed through
        # api_base_url anyway so a sandbox override still reaches this provider.
        return await self.api_base_url(RAZORPAY_API_URL, RAZORPAY_API_URL)

    async def _razorpay_request(self, method: str, path: str, **kwargs) -> dict:
        """Make authenticated Razorpay API request (Basic Auth, JSON).

        Raises `httpx.HTTPStatusError` for a non-2xx answer and UserError when Razorpay
        cannot be reached."""
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.request(
                    method,
                    f"{(await self._razorpay_base_url())}{path}",
                    auth=(self.razorpay_key_id, self.razorpay_key_secret),
                    **kwargs,
                )
        except httpx.HTTPError as e:
            logger.error("Razorpay could not be reached: %s", type(e).__name__)
            raise UserError(t("Razorpay could not be reached. Please try again."))
        response.raise_for_status()
        return response.json() if response.content else {}

    async def _razorpay_create(self, path: str, body: dict) -> dict:
        """POST that creates a checkout object, with Razorpay's reason on a refusal."""
        try:
            return await self._razorpay_request("POST", path, json=body)
        except httpx.HTTPStatusError as e:
            raise UserError(t("Razorpay: {detail}", detail=_razorpay_error(e)))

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

        # Razorpay's own header, not whichever signature-like header the route found first.
        provided = (headers or {}).get("x-razorpay-signature") or signature or ""
        if not provided:
            return False
        try:
            expected = hmac.new(
                self.razorpay_webhook_secret.encode(),
                payload,
                hashlib.sha256,
            ).hexdigest()
            return hmac.compare_digest(expected, provided)
        except Exception as e:
            logger.warning(f"Razorpay webhook signature verification failed: {e}")
            return False

    async def supports_qr(self) -> bool:
        # Razorpay can generate a dynamic UPI QR (POS scan-to-pay) — independent of the
        # web presentation. Cooperative override (only claim for a Razorpay integration).
        if await self._is_razorpay():
            return True
        return await super().supports_qr()

    async def create_payment_session(self, transaction, integration_type: str = "Redirect") -> dict:
        """Create Razorpay Payment Link and return redirect URL."""
        if not await self._is_razorpay():
            return await super().create_payment_session(transaction, integration_type)

        if not self.razorpay_key_secret:
            raise UserError("Razorpay key secret is not configured.")

        # Dynamic UPI QR (the POS / account-to-account path): a fixed-amount, single-use
        # QR the customer scans in any UPI app; the `qr_code.credited` webhook confirms.
        if integration_type == "QR Code":
            await transaction.fetch_related("currency")
            # UPI settles in INR only.
            if transaction.currency and transaction.currency.name.upper() != "INR":
                raise UserError(t("A UPI QR code can only take a payment in INR."))
            qr = await self._razorpay_create(
                "/v1/payments/qr_codes",
                {
                    "type": "upi_qr",
                    "usage": "single_use",
                    "fixed_amount": True,
                    "payment_amount": _to_minor(transaction.amount, transaction.currency),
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

        # Razorpay Checkout (embedded, on-page modal): create an Order; the browser mount
        # opens rzp Checkout with it — Razorpay's own modal presents UPI/cards/netbanking/
        # wallets. capture is confirmed by the payment.captured webhook.
        if integration_type == "Embedded JS":
            await transaction.fetch_related("currency")
            currency = transaction.currency.name.upper() if transaction.currency else "INR"
            amount_minor = _to_minor(transaction.amount, transaction.currency)
            # `receipt` is Razorpay's idempotency key for an order (max 40 characters).
            order = await self._razorpay_create(
                "/v1/orders",
                {
                    "amount": amount_minor,
                    "currency": currency,
                    "receipt": transaction.reference[:40],
                    "notes": {
                        "transaction_ref": transaction.reference,
                        "transaction_id": str(transaction.id),
                    },
                },
            )
            transaction.gateway_reference = order["id"]
            await transaction.save()
            return {
                "integration_type": "Embedded JS",
                "client_config": {
                    "key_id": self.razorpay_key_id,
                    "order_id": order["id"],
                    "amount": amount_minor,
                    "currency": currency,
                    "js_url": "https://checkout.razorpay.com/v1/checkout.js",
                },
            }

        await transaction.fetch_related("currency", "contact")
        currency = transaction.currency.name.upper() if transaction.currency else "INR"
        amount_subunits = _to_minor(transaction.amount, transaction.currency)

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

        result = await self._razorpay_create("/v1/payment_links/", link_data)

        # Store payment link ID as gateway reference
        transaction.gateway_reference = result["id"]
        await transaction.save()

        redirect_url = result.get("short_url")
        if not redirect_url:
            raise UserError("Razorpay did not return a redirect URL.")

        return {
            "integration_type": "Redirect",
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
        """Process Razorpay webhook events.

        A Razorpay event names several objects — the payment (`pay_`), its order
        (`order_`), the payment link (`plink_`) or QR code (`qr_`) — and which of them we
        stored depends on the flow and on how far the attempt got (the return replaces the
        link/order id with the captured payment id). So the event is matched against
        whichever of its ids a transaction of THIS integration actually holds; reporting
        only the payment id matched nothing for an order or a link, and the payment was
        never confirmed by webhook."""
        if not await self._is_razorpay():
            return await super().process_webhook(event_type, payload)

        body = payload.get("payload") or {}
        payment_entity = (body.get("payment") or {}).get("entity") or {}
        link_entity = (body.get("payment_link") or {}).get("entity") or {}
        qr_entity = (body.get("qr_code") or {}).get("entity") or {}
        refund_entity = (body.get("refund") or {}).get("entity") or {}

        payment_id = payment_entity.get("id") or refund_entity.get("payment_id")
        candidates = [
            payment_id,
            qr_entity.get("id"),
            link_entity.get("id"),
            payment_entity.get("order_id") or link_entity.get("order_id"),
        ]
        reference = await self._razorpay_match(candidates)

        # Dynamic-QR credit: the customer paid the QR.
        if event_type == "qr_code.credited":
            status = "captured"
        elif event_type == "refund.processed":
            # The money has gone back: this refund, for what it returned. A partial refund
            # books that part, never the whole sale. (`refund.created` precedes it and has
            # returned nothing yet.)
            status = "refunded"
        else:
            status = _EVENT_STATUS.get(event_type, "unhandled")

        refund_amount = refund_reference = None
        if status == "refunded" and refund_entity:
            held = await get_model("PaymentTransaction").filter(
                gateway_reference=reference, integration=self.id).first() if reference else None
            if held:
                await held.fetch_related("currency")
            refund_amount = _to_major(refund_entity.get("amount"), held.currency if held else None)
            refund_reference = refund_entity.get("id")

        payment_method_type = payment_entity.get("method") or ("upi" if qr_entity else None)
        payment_method_details = None
        if payment_method_type:
            payment_method_details = {
                "method": payment_method_type,
                # The captured payment id is what a refund needs, whatever we matched on.
                "payment_id": payment_entity.get("id"),
            }
            if payment_method_type == "card":
                card = payment_entity.get("card") or {}
                payment_method_details["network"] = card.get("network")
                payment_method_details["last4"] = card.get("last4")
            elif payment_method_type == "upi":
                payment_method_details["vpa"] = payment_entity.get("vpa")

        error_message = None
        if status == "failed":
            error_message = payment_entity.get("error_description") or payment_entity.get("error_reason")

        return {
            "status": status,
            "transaction_reference": reference,
            "gateway_status": event_type,
            "error_message": error_message,
            "payment_method_type": payment_method_type,
            "payment_method_details": payment_method_details,
            "refund_amount": refund_amount,
            "refund_reference": refund_reference,
        }

    async def _razorpay_match(self, candidates) -> str | None:
        """The first of an event's ids that a transaction of this integration holds as its
        gateway reference — or None, which the route acknowledges without acting."""
        ids = [c for c in candidates if c]
        if not ids:
            return None
        held = await get_model("PaymentTransaction").filter(
            gateway_reference__in=ids, integration=self.id
        ).all()
        stored = {t_.gateway_reference for t_ in held}
        return next((c for c in ids if c in stored), None)

    async def process_return(self, request_data: dict, transaction=None) -> dict:
        """Handle return from Razorpay Payment Link redirect."""
        if not await self._is_razorpay():
            return await super().process_return(request_data, transaction)

        # Read the object THIS attempt created — its payment link (`plink_`) or Checkout
        # order (`order_`), stored when it was made. The callback's own parameters were
        # trusted before: their HMAC proves Razorpay signed them, NOT that they are about
        # this attempt — any paid link's genuine callback, replayed with this attempt's
        # reference, read as paid. The query string is now only the browser's copy.
        reference = (transaction.gateway_reference if transaction else None) or ""
        presented = request_data.get("razorpay_payment_link_id") or request_data.get("razorpay_order_id")
        if presented and reference and presented != reference:
            logger.warning(
                "Razorpay return for %s named %s; reading the stored %s instead",
                transaction.reference, presented, reference,
            )

        try:
            if reference.startswith("plink_"):
                link = await self._razorpay_request("GET", f"/v1/payment_links/{reference}")
                captured = next(
                    (p for p in (link.get("payments") or []) if p.get("status") == "captured"), None
                )
                status = "captured" if link.get("status") == "paid" else "pending"
                return {
                    "status": status,
                    # The captured payment (`pay_`) is what a refund needs; the link id stays
                    # the reference until there is one.
                    "gateway_reference": (captured or {}).get("payment_id") or reference,
                    "gateway_object": link.get("id"),
                    "merchant_reference": link.get("reference_id"),
                    **self._razorpay_held(link.get("amount_paid"), link.get("currency"), transaction),
                    "payment_method_type": (captured or {}).get("method"),
                    "payment_method_details": {"payment_id": captured.get("payment_id")} if captured else None,
                }

            if reference.startswith("order_"):
                items = (
                    await self._razorpay_request("GET", f"/v1/orders/{reference}/payments")
                ).get("items") or []
                captured = next((i for i in items if i.get("status") == "captured"), None)
                if not captured:
                    return {"status": "pending", "gateway_reference": reference}
                return {
                    "status": "captured",
                    "gateway_reference": captured.get("id") or reference,
                    "gateway_object": captured.get("order_id"),
                    **self._razorpay_held(captured.get("amount"), captured.get("currency"), transaction),
                    "payment_method_type": captured.get("method"),
                }
        except Exception as e:
            logger.error("Razorpay return for %s could not be read: %s", reference, e)
            return {"status": "pending", "gateway_reference": reference or None}

        return {"status": "pending"}

    def _razorpay_held(self, minor, currency, transaction) -> dict:
        """A Razorpay amount (minor units) as major-unit amount + currency. Converted with
        the attempt's own currency exponent; a currency other than the attempt's is
        reported as-is and the return's verification refuses it."""
        own = transaction.currency if transaction else None
        return {"amount": _to_major(minor, own), "currency": currency}

    async def fetch_transaction_status(self, transaction) -> dict:
        """Read the authoritative state from Razorpay, by whichever reference was stored:
        a payment link (`plink_`), a QR code (`qr_`), an order (`order_`) or a captured
        payment (`pay_`)."""
        if not await self._is_razorpay():
            return await super().fetch_transaction_status(transaction)

        reference = (transaction.gateway_reference if transaction else None) or ""
        try:
            if reference.startswith("plink_"):
                link = await self._razorpay_request("GET", f"/v1/payment_links/{reference}")
                status_map = {
                    "paid": "captured",
                    "partially_paid": "pending",
                    "created": "pending",
                    "expired": "cancelled",
                    "cancelled": "cancelled",
                }
                return {
                    "status": status_map.get(link.get("status"), "pending"),
                    "gateway_reference": reference,
                }

            if reference.startswith("pay_"):
                payment = await self._razorpay_request("GET", f"/v1/payments/{reference}")
                status_map = {
                    "captured": "captured",
                    "authorized": "authorized",
                    "failed": "failed",
                    "created": "pending",
                }
                return {
                    "status": status_map.get(payment.get("status"), "pending"),
                    "gateway_reference": reference,
                    "payment_method_type": payment.get("method"),
                }

            if reference.startswith(("order_", "qr_")):
                path = (
                    f"/v1/orders/{reference}/payments"
                    if reference.startswith("order_")
                    else f"/v1/payments/qr_codes/{reference}/payments"
                )
                items = (await self._razorpay_request("GET", path)).get("items") or []
                captured = next((i for i in items if i.get("status") == "captured"), None)
                if captured:
                    return {
                        "status": "captured",
                        "gateway_reference": captured.get("id") or reference,
                        "payment_method_type": captured.get("method"),
                    }
                return {"status": "pending", "gateway_reference": reference}
        except Exception as e:
            logger.error("Failed to fetch Razorpay status for %s: %s", reference, e)
            return {"status": "unknown"}

        return {"status": "unknown"}

    async def refund_transaction(self, transaction, amount: float = None) -> dict:
        """Process Razorpay refund.

        Sent with `X-Refund-Idempotency` bound to this refund of the transaction
        (`refund_idempotency_key`): a retry after a timeout gets the first refund back
        instead of a second one, and the next refund is a new one."""
        if not await self._is_razorpay():
            return await super().refund_transaction(transaction, amount)

        if not self.razorpay_key_secret:
            raise UserError("Razorpay key secret is not configured.")

        # gateway_reference is the payment id (pay_xxx) once the return has read the
        # capture; before that it is the link/order/QR id, and the captured payment id
        # lives in payment_method_details (written by the webhook).
        payment_id = transaction.gateway_reference
        if not (payment_id or "").startswith("pay_"):
            payment_id = (transaction.payment_method_details or {}).get("payment_id")
        if not (payment_id or "").startswith("pay_"):
            return {
                "success": False,
                "error_message": t("Payment ID not available for refund. Payment may not have been captured yet."),
            }

        try:
            await transaction.fetch_related("currency")
            refund_data = {
                "amount": _to_minor(amount or transaction.amount, transaction.currency),
                "notes": {"transaction_ref": transaction.reference},
            }
            result = await self._razorpay_request(
                "POST",
                f"/v1/payments/{payment_id}/refund",
                json=refund_data,
                # Letters, digits, hyphens and underscores only, at least 10 characters.
                headers={"X-Refund-Idempotency": re.sub(
                    r"[^A-Za-z0-9_-]", "-", await transaction.refund_idempotency_key()
                )},
            )
        except httpx.HTTPStatusError as e:
            return {"success": False,
                    "error_message": t("Razorpay refund failed: {detail}", detail=_razorpay_error(e))}
        except UserError as e:
            return {"success": False, "error_message": str(e)}

        if result.get("status") == "failed":
            return {"success": False, "error_message": t("Razorpay could not process the refund.")}
        return {
            "success": True,
            "refund_reference": result.get("id"),
        }

    async def get_client_config(self) -> dict:
        """Get client-side configuration (not used - redirect only)."""
        if not await self._is_razorpay():
            return await super().get_client_config()

        return {}
