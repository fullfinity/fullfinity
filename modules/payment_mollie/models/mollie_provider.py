# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import money_digits, round_money

import httpx
import logging
import re

logger = logging.getLogger(__name__)

MOLLIE_API_URL = "https://api.mollie.com/v2"

# A Mollie payment id. The webhook body is unsigned, so its `id` is checked against this
# before it goes anywhere near a request path.
_PAYMENT_ID = re.compile(r"^tr_[A-Za-z0-9]+$")

# Mollie payment status → our transaction status. ONE table, read by the webhook, the
# return and the reconciliation sweep alike.
_STATUS_MAP = {
    "paid": "captured",
    "authorized": "authorized",
    "failed": "failed",
    "canceled": "cancelled",
    "expired": "cancelled",
    "pending": "pending",
    "open": "pending",
}


def _mollie_value(amount, currency) -> str:
    """A Mollie amount value: a decimal STRING in the major unit, with exactly the
    currency's decimals ("20.00" EUR, "2000" JPY)."""
    # Mollie rejects a value with the wrong number of decimals; the currency's own
    # (money_digits: 2, 0 for JPY/ISK/KRW, 3 for a dinar) is what it expects.
    places = money_digits(currency)
    return f"{round_money(amount, currency):.{places}f}"


def _mollie_error(error: httpx.HTTPStatusError) -> str:
    """Mollie's own explanation from its error body — `detail` of the problem+json
    envelope — never the raw body."""
    try:
        body = error.response.json()
    except ValueError:
        body = {}
    detail = body.get("detail") if isinstance(body, dict) else None
    return (detail or t("Mollie answered HTTP {status}.", status=error.response.status_code))[:200]


class MollieIntegration(Model):
    """Extends Integration with Mollie-specific fields and methods."""

    __inherit__ = "Integration"

    # Mollie-specific fields (stored on Integration, company_scoped)
    # The API key prefix (test_ or live_) determines the mode.
    mollie_api_key = Encrypted(
        description="API Key",
        hint="test_... or live_...",
        company_scoped=True,
    )

    async def _is_mollie(self) -> bool:
        """Check if this integration is Mollie."""
        await self.fetch_related("module")
        return self.module and self.module.identifier == "payment_mollie"

    async def _mollie_base_url(self) -> str:
        # One published host for both networks — the API key prefix (test_/live_) decides
        # which. Routed through api_base_url anyway so a sandbox override still reaches it.
        return await self.api_base_url(MOLLIE_API_URL, MOLLIE_API_URL)

    async def _mollie_request(self, method: str, path: str, **kwargs) -> dict:
        """Make authenticated Mollie API request.

        Raises `httpx.HTTPStatusError` for a non-2xx answer (the caller decides what a 404
        means) and UserError when Mollie cannot be reached at all."""
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {self.mollie_api_key}"
        headers.setdefault("Content-Type", "application/json")

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.request(
                    method,
                    f"{(await self._mollie_base_url())}{path}",
                    headers=headers,
                    **kwargs,
                )
        except httpx.HTTPError as e:
            logger.error("Mollie could not be reached: %s", type(e).__name__)
            raise UserError(t("Mollie could not be reached. Please try again."))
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

        Mollie's signed next-gen webhooks (X-Mollie-Signature, HMAC-SHA256) exist, but as of
        2026-11 Mollie still directs payment updates to classic webhooks, so payments use the
        classic ones: the body is only a hint and is never believed.
        """
        if not await self._is_mollie():
            return await super().verify_webhook_signature(payload, signature, headers)

        # Always accept — Mollie sends only the payment ID, no signature.
        # The real verification happens in process_webhook by fetching the status from Mollie.
        return True

    async def create_payment_session(self, transaction, integration_type: str = "Redirect") -> dict:
        """Create Mollie Payment and return redirect URL to hosted checkout."""
        if not await self._is_mollie():
            return await super().create_payment_session(transaction, integration_type)

        if not self.mollie_api_key:
            raise UserError("Mollie API key is not configured.")

        await transaction.fetch_related("currency", "contact", "company")
        currency = transaction.currency.name.upper() if transaction.currency else "EUR"
        # Mollie requires the amount as a string with exactly the currency's decimals
        # ("10.00" EUR, but "1000" JPY — "1000.00" is rejected).
        amount = _mollie_value(transaction.amount, transaction.currency)

        return_url = self._mollie_build_return_url(transaction)
        cancel_url = self._build_cancel_url(transaction)

        # Classic payment webhook: Mollie POSTs only `id=tr_…` here; process_webhook reads
        # the payment back from the API. Built from the configured base URL (the same one
        # the integration form shows), not from wherever the payer was sent back to.
        base_url = (await get_app_config(
            "base_url", transaction.company.id if transaction.company else None
        ) or "").rstrip("/")
        webhook_url = f"{base_url}/payment/webhook/{self.id}" if base_url else None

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
        if transaction.contact and transaction.contact.email:
            payment_data["billingEmail"] = transaction.contact.email

        try:
            result = await self._mollie_request(
                "POST",
                "/payments",
                json=payment_data,
            )
        except httpx.HTTPStatusError as e:
            raise UserError(t("Mollie: {detail}", detail=_mollie_error(e)))

        # Store Mollie payment ID as gateway reference
        transaction.gateway_reference = result["id"]
        await transaction.save()

        # Get checkout URL from _links
        redirect_url = result.get("_links", {}).get("checkout", {}).get("href")
        if not redirect_url:
            raise UserError("Mollie did not return a checkout URL.")

        return {
            "integration_type": "Redirect",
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
        Process a Mollie (classic) payment webhook.

        The call is a HINT, never a statement: Mollie POSTs only the payment id (id=tr_xxx),
        unsigned, so nothing in the body is believed. The payment is read back from the
        Mollie API with OUR key, and only what Mollie answers is reported. A forged call can
        therefore do no more than make us re-read a payment that is genuinely in our
        account; an id Mollie does not know (404) is acknowledged and changes nothing.
        """
        if not await self._is_mollie():
            return await super().process_webhook(event_type, payload)

        payment_id = payload.get("id")
        if not isinstance(payment_id, str) or not _PAYMENT_ID.match(payment_id):
            logger.warning("Mollie webhook without a usable payment id")
            return {"status": "unhandled", "transaction_reference": None}

        try:
            payment = await self._mollie_request("GET", f"/payments/{payment_id}")
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                # Not a payment in this account — a forged or misrouted call.
                logger.warning("Mollie webhook named a payment this account does not hold")
                return {"status": "unhandled", "transaction_reference": None}
            # Mollie itself is failing: raise, so the route answers 5xx and Mollie retries.
            raise

        mapped = self._mollie_map_payment(payment, payment_id)
        status = mapped["status"]

        # Mollie calls the same webhook when a paid payment is refunded, and the payment
        # stays "paid": what has gone back is `amountRefunded`, all of it so far.
        refunded_total = None
        if status == "captured":
            try:
                refunded_total = float((payment.get("amountRefunded") or {}).get("value"))
            except (TypeError, ValueError):
                refunded_total = None
            if refunded_total:
                status = "refunded"
            else:
                refunded_total = None

        # Extract payment method details
        payment_method_details = None
        payment_method_type = payment.get("method")

        if payment_method_type:
            payment_method_details = {
                "method": payment_method_type,
            }
            details = payment.get("details") or {}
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
            error_message = (payment.get("details") or {}).get("failureMessage") or (
                payment.get("details") or {}
            ).get("failureReason")

        return {
            "status": status,
            "transaction_reference": payment.get("id") or payment_id,
            "gateway_status": payment.get("status"),
            "error_message": error_message,
            "payment_method_type": payment_method_type,
            "payment_method_details": payment_method_details,
            "return_reason": mapped.get("return_reason"),
            "refunded_total": refunded_total,
        }

    async def process_return(self, request_data: dict, transaction=None) -> dict:
        """
        Handle return from Mollie checkout.

        Mollie doesn't append any status parameters to the return URL.
        We fetch the payment status from the API using the stored gateway reference.
        """
        if not await self._is_mollie():
            return await super().process_return(request_data, transaction)

        # Mollie appends nothing to the return URL, so the payment is read from the API by
        # the id we stored. This used to return a bare "pending" and defer to the webhook —
        # which meant that on an instance with no webhook reachable (a private network, a
        # missing endpoint) the payment was never confirmed at all.
        return await self.fetch_transaction_status(transaction)

    async def fetch_transaction_status(self, transaction) -> dict:
        """Read the payment's authoritative state from Mollie."""
        if not await self._is_mollie():
            return await super().fetch_transaction_status(transaction)

        payment_id = transaction.gateway_reference if transaction else None
        if not payment_id:
            return {"status": "unknown"}

        try:
            payment = await self._mollie_request("GET", f"/payments/{payment_id}")
        except (httpx.HTTPStatusError, UserError) as e:
            logger.error("Failed to fetch Mollie payment %s: %s", payment_id, e)
            return {"status": "unknown"}

        return self._mollie_map_payment(payment, payment_id)

    def _mollie_map_payment(self, payment: dict, payment_id: str = None) -> dict:
        """Map a Mollie payment to our transaction status. Shared by the return and the
        reconciliation sweep so both read a payment the same way."""
        status = _STATUS_MAP.get(payment.get("status"), "pending")

        # A settled direct debit the customer's bank later pulled back comes back as a
        # chargeback, while the payment itself stays "paid". Without this the sweep would
        # keep reporting captured for money that has gone back.
        if status == "captured" and payment.get("amountChargedBack"):
            return {
                "status": "returned",
                "gateway_reference": payment.get("id") or payment_id,
                "return_reason": "The bank reversed this direct debit.",
            }

        # What Mollie holds for this payment, for the return's verification. Mollie amounts
        # are decimal STRINGS in the major unit.
        money = payment.get("amount") or {}
        try:
            amount = float(money.get("value"))
        except (TypeError, ValueError):
            amount = None
        return {
            "status": status,
            "gateway_reference": payment.get("id") or payment_id,
            "payment_method_type": payment.get("method"),
            "gateway_object": payment.get("id"),
            "merchant_reference": (payment.get("metadata") or {}).get("transaction_ref"),
            "amount": amount,
            "currency": money.get("currency"),
        }

    async def refund_transaction(self, transaction, amount: float = None) -> dict:
        """Process Mollie refund.

        Sent with an Idempotency-Key bound to this refund of the transaction
        (`refund_idempotency_key`): a retry after a timeout replays Mollie's first answer
        instead of returning the money twice, and the next refund is a new one."""
        if not await self._is_mollie():
            return await super().refund_transaction(transaction, amount)

        if not self.mollie_api_key:
            raise UserError("Mollie API key is not configured.")

        payment_id = transaction.gateway_reference
        if not payment_id or not _PAYMENT_ID.match(payment_id):
            return {"success": False,
                    "error_message": t("No Mollie payment is recorded for this transaction.")}

        await transaction.fetch_related("currency")
        currency = transaction.currency.name.upper() if transaction.currency else "EUR"
        refund_data = {
            "amount": {
                "currency": currency,
                "value": _mollie_value(amount or transaction.amount, transaction.currency),
            },
            "description": f"Refund {transaction.reference}"[:140],
        }

        try:
            result = await self._mollie_request(
                "POST",
                f"/payments/{payment_id}/refunds",
                json=refund_data,
                headers={"Idempotency-Key": await transaction.refund_idempotency_key()},
            )
        except httpx.HTTPStatusError as e:
            return {"success": False,
                    "error_message": t("Mollie refund failed: {detail}", detail=_mollie_error(e))}
        except UserError as e:
            return {"success": False, "error_message": str(e)}

        if result.get("status") == "failed":
            return {"success": False, "error_message": t("Mollie could not process the refund.")}
        return {
            "success": True,
            "refund_reference": result.get("id"),
        }

    async def get_client_config(self) -> dict:
        """Get client-side configuration (not used - redirect only)."""
        if not await self._is_mollie():
            return await super().get_client_config()

        return {}
