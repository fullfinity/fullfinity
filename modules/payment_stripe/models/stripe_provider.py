from fullfinity.engine.base import *

import asyncio
import hashlib
import hmac
import httpx
import logging
import time

logger = logging.getLogger(__name__)

STRIPE_API_URL = "https://api.stripe.com"

# How long to wait for the customer to present their card at the terminal.
_TERMINAL_POLL_INTERVAL_S = 1.0
_TERMINAL_POLL_ATTEMPTS = 90


class StripeIntegration(Model):
    """Extends Integration with Stripe-specific fields and methods."""

    __inherit__ = "Integration"

    # Stripe-specific fields (stored on Integration, company_scoped)
    stripe_publishable_key = Char(
        max_length=255,
        description="Publishable Key",
        hint="pk_test_... or pk_live_...",
        company_scoped=True,
    )
    stripe_secret_key = Char(
        max_length=255,
        description="Secret Key",
        hint="sk_test_... or sk_live_...",
        company_scoped=True,
    )
    stripe_webhook_secret = Char(
        max_length=255,
        description="Webhook Signing Secret",
        hint="whsec_...",
        company_scoped=True,
    )

    async def _is_stripe(self) -> bool:
        """Check if this integration is Stripe."""
        await self.fetch_related("module")
        return self.module and self.module.identifier == "payment_stripe"

    async def _stripe_request(self, method: str, path: str, **kwargs) -> dict:
        """Make authenticated Stripe API request (form-encoded)."""
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {self.stripe_secret_key}"

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.request(
                method,
                f"{STRIPE_API_URL}{path}",
                headers=headers,
                **kwargs,
            )
            response.raise_for_status()
            return response.json() if response.content else {}

    async def enable_integration(self):
        """Enable Stripe integration after validating credentials."""
        if await self._is_stripe():
            if not self.stripe_publishable_key:
                raise UserError("Please enter your Stripe Publishable Key before enabling.")
            if not self.stripe_secret_key:
                raise UserError("Please enter your Stripe Secret Key before enabling.")
        await super().enable_integration()

    async def verify_webhook_signature(self, payload: bytes, signature: str, headers: dict = None) -> bool:
        """Verify Stripe webhook signature using HMAC-SHA256."""
        if not await self._is_stripe():
            return await super().verify_webhook_signature(payload, signature, headers)

        if not self.stripe_webhook_secret:
            logger.warning(f"Stripe integration {self.id} has no webhook secret configured")
            return False

        try:
            # Parse signature header: t=timestamp,v1=signature
            sig_parts = {}
            for item in signature.split(","):
                key, _, value = item.strip().partition("=")
                sig_parts.setdefault(key, value)

            timestamp = sig_parts.get("t")
            expected_sig = sig_parts.get("v1")

            if not timestamp or not expected_sig:
                logger.warning("Stripe signature header missing t or v1")
                return False

            # Reject if timestamp is too old (5 min tolerance)
            if abs(time.time() - int(timestamp)) > 300:
                logger.warning("Stripe webhook timestamp too old")
                return False

            # Compute expected signature
            signed_payload = f"{timestamp}.".encode() + payload
            computed_sig = hmac.new(
                self.stripe_webhook_secret.encode(),
                signed_payload,
                hashlib.sha256,
            ).hexdigest()

            if not hmac.compare_digest(computed_sig, expected_sig):
                logger.warning("Stripe webhook signature mismatch")
                return False

            return True

        except Exception as e:
            logger.warning(f"Stripe signature verification failed: {e}")
            return False

    async def create_payment_session(self, transaction, integration_type: str = "redirect") -> dict:
        """Create Stripe PaymentIntent or Checkout Session."""
        if not await self._is_stripe():
            return await super().create_payment_session(transaction, integration_type)

        if not self.stripe_secret_key:
            raise UserError("Stripe secret key is not configured.")

        await transaction.fetch_related("currency", "contact")
        currency = transaction.currency.name.lower() if transaction.currency else "usd"
        amount_cents = int(transaction.amount * 100)

        metadata = {
            "transaction_ref": transaction.reference,
            "transaction_id": str(transaction.id),
        }

        if integration_type == "embedded_js":
            # PaymentIntent for Stripe Elements (embedded card form)
            intent_data = {
                "amount": amount_cents,
                "currency": currency,
                "metadata[transaction_ref]": metadata["transaction_ref"],
                "metadata[transaction_id]": metadata["transaction_id"],
                "automatic_payment_methods[enabled]": "true",
            }

            # Add customer email if available
            if transaction.contact:
                await transaction.contact.fetch_related()
                if transaction.contact.email:
                    intent_data["receipt_email"] = transaction.contact.email

            intent = await self._stripe_request(
                "POST",
                "/v1/payment_intents",
                data=intent_data,
            )

            transaction.gateway_reference = intent["id"]
            await transaction.save()

            return {
                "integration_type": "embedded_js",
                "client_config": {
                    "publishable_key": self.stripe_publishable_key,
                    "client_secret": intent["client_secret"],
                    "js_url": "https://js.stripe.com/v3/",
                },
            }

        else:
            # Checkout Session for redirect flow (hosted checkout)
            session_data = {
                "payment_method_types[0]": "card",
                "line_items[0][price_data][currency]": currency,
                "line_items[0][price_data][unit_amount]": amount_cents,
                "line_items[0][price_data][product_data][name]": f"Payment {transaction.reference}",
                "line_items[0][quantity]": 1,
                "mode": "payment",
                "success_url": self._stripe_build_return_url(transaction, "success"),
                "cancel_url": self._stripe_build_return_url(transaction, "cancel"),
                "metadata[transaction_ref]": metadata["transaction_ref"],
                "metadata[transaction_id]": metadata["transaction_id"],
            }

            # Add customer email if available
            if transaction.contact and transaction.contact.email:
                session_data["customer_email"] = transaction.contact.email

            # Save the card for future off-session charges if the customer opted in.
            if transaction.save_payment_method:
                session_data["payment_intent_data[setup_future_usage]"] = "off_session"
                session_data["customer_creation"] = "always"

            session = await self._stripe_request(
                "POST",
                "/v1/checkout/sessions",
                data=session_data,
            )

            # Store the Checkout Session id (cs_...) as the reference: that's what
            # the `checkout.session.completed` webhook carries, so capture matching
            # works. The payment_intent (needed for refunds) is derived from the
            # session at refund time — see refund_transaction.
            transaction.gateway_reference = session["id"]
            await transaction.save()

            return {
                "integration_type": "redirect",
                "redirect_url": session["url"],
            }

    def _stripe_build_return_url(self, transaction, status: str) -> str:
        """Build return URL with transaction reference."""
        base_url = transaction.return_url if status == "success" else transaction.cancel_url
        if not base_url:
            return ""
        separator = "&" if "?" in base_url else "?"
        url = f"{base_url}{separator}txn={transaction.reference}"
        # For success URL, add Stripe's session_id placeholder so we can verify payment
        if status == "success":
            url += "&session_id={CHECKOUT_SESSION_ID}"
        return url

    async def process_webhook(self, event_type: str, payload: dict) -> dict:
        """Process Stripe webhook events."""
        if not await self._is_stripe():
            return await super().process_webhook(event_type, payload)

        data_obj = payload.get("data", {}).get("object", {})

        # Map Stripe events to transaction status
        status_map = {
            "payment_intent.succeeded": "captured",
            "payment_intent.payment_failed": "failed",
            "payment_intent.canceled": "cancelled",
            "payment_intent.processing": "pending",
            "checkout.session.completed": "captured",
            "checkout.session.expired": "cancelled",
            "charge.refunded": "refunded",
            "charge.refund.updated": "refunded",
        }

        status = status_map.get(event_type, "pending")

        # Extract payment method details if available
        payment_method_details = None
        payment_method_type = None

        if "payment_method_details" in data_obj:
            pm = data_obj["payment_method_details"]
            payment_method_type = pm.get("type")
            if payment_method_type == "card":
                card = pm.get("card", {})
                payment_method_details = {
                    "brand": card.get("brand"),
                    "last4": card.get("last4"),
                    "exp_month": card.get("exp_month"),
                    "exp_year": card.get("exp_year"),
                }

        # Get error message if failed
        error_message = None
        if status == "failed":
            last_error = data_obj.get("last_payment_error", {})
            error_message = last_error.get("message")

        return {
            "status": status,
            "transaction_reference": data_obj.get("id") or data_obj.get("payment_intent"),
            "gateway_status": event_type,
            "error_message": error_message,
            "payment_method_type": payment_method_type,
            "payment_method_details": payment_method_details,
        }

    async def process_return(self, request_data: dict) -> dict:
        """Handle return from Stripe Checkout redirect."""
        if not await self._is_stripe():
            return await super().process_return(request_data)

        # Stripe Checkout returns with session_id in some cases
        session_id = request_data.get("session_id")

        if session_id:
            session = await self._stripe_request(
                "GET",
                f"/v1/checkout/sessions/{session_id}",
            )

            return {
                "status": "captured" if session.get("payment_status") == "paid" else "pending",
                "gateway_reference": session.get("payment_intent"),
            }

        # For PaymentIntent flow, status is updated via webhook
        return {"status": "pending"}

    async def refund_transaction(self, transaction, amount: float = None) -> dict:
        """Process Stripe refund."""
        if not await self._is_stripe():
            return await super().refund_transaction(transaction, amount)

        if not self.stripe_secret_key:
            raise UserError("Stripe secret key is not configured.")

        try:
            # Stripe refunds key on the PaymentIntent (pi_). Embedded-flow
            # transactions already store the pi_ as the reference; Checkout-flow
            # transactions store the session id (cs_), so resolve its PaymentIntent.
            payment_intent = transaction.gateway_reference
            if payment_intent and payment_intent.startswith("cs_"):
                session = await self._stripe_request(
                    "GET",
                    f"/v1/checkout/sessions/{payment_intent}",
                )
                payment_intent = session.get("payment_intent")
            if not payment_intent:
                return {
                    "success": False,
                    "error_message": "No Stripe PaymentIntent found for this transaction.",
                }

            refund_data = {"payment_intent": payment_intent}
            if amount:
                refund_data["amount"] = int(amount * 100)

            refund = await self._stripe_request(
                "POST",
                "/v1/refunds",
                data=refund_data,
            )

            return {
                "success": True,
                "refund_reference": refund["id"],
            }
        except httpx.HTTPStatusError as e:
            return {
                "success": False,
                "error_message": f"Stripe refund failed: {e.response.text}",
            }
        except Exception as e:
            return {
                "success": False,
                "error_message": str(e),
            }

    async def get_client_config(self) -> dict:
        """Get client-side configuration for Stripe Elements."""
        if not await self._is_stripe():
            return await super().get_client_config()

        return {
            "publishable_key": self.stripe_publishable_key,
            "js_url": "https://js.stripe.com/v3/",
        }

    # --- Tokenization ---

    async def supports_tokenization(self) -> bool:
        # Cooperative override: only claim for a Stripe integration, else defer up the
        # chain. (Works today as the sole overrider; this keeps it correct if another
        # provider later overrides supports_tokenization too — same fix as supports_terminal.)
        if await self._is_stripe():
            return True
        return await super().supports_tokenization()

    async def save_token_from_transaction(self, transaction) -> dict:
        """Resolve the Stripe payment method (and its customer) from a captured
        transaction so it can be charged off-session later."""
        if not await self._is_stripe():
            return await super().save_token_from_transaction(transaction)

        ref = transaction.gateway_reference
        if not ref:
            return {}

        pi_id, customer_id = ref, None
        if ref.startswith("cs_"):
            session = await self._stripe_request("GET", f"/v1/checkout/sessions/{ref}")
            pi_id = session.get("payment_intent")
            customer_id = session.get("customer")
        if not pi_id:
            return {}

        pi = await self._stripe_request("GET", f"/v1/payment_intents/{pi_id}")
        payment_method_id = pi.get("payment_method")
        customer_id = customer_id or pi.get("customer")
        if not payment_method_id or not customer_id:
            return {}

        pm = await self._stripe_request("GET", f"/v1/payment_methods/{payment_method_id}")
        card = pm.get("card") or {}
        return {
            "token_reference": payment_method_id,
            "payment_method_type": pm.get("type"),
            "payment_method_details": {
                "brand": card.get("brand"),
                "last4": card.get("last4"),
                "exp_month": card.get("exp_month"),
                "exp_year": card.get("exp_year"),
                # Needed to charge this method off-session.
                "stripe_customer": customer_id,
            },
        }

    async def charge_saved_token(self, transaction, token, amount: float) -> dict:
        """Charge a saved Stripe payment method off-session (confirmed immediately)."""
        if not await self._is_stripe():
            return await super().charge_saved_token(transaction, token, amount)

        await transaction.fetch_related("currency")
        currency = transaction.currency.name.lower() if transaction.currency else "usd"
        amount_cents = int(round(float(amount) * 100))
        customer_id = (token.payment_method_details or {}).get("stripe_customer")

        data = {
            "amount": amount_cents,
            "currency": currency,
            "payment_method": token.token_reference,
            "off_session": "true",
            "confirm": "true",
            "metadata[transaction_id]": str(transaction.id),
            "metadata[transaction_ref]": transaction.reference,
        }
        if customer_id:
            data["customer"] = customer_id

        try:
            intent = await self._stripe_request("POST", "/v1/payment_intents", data=data)
        except httpx.HTTPStatusError as e:
            return {
                "status": "failed",
                "gateway_reference": None,
                "error_message": f"Stripe charge failed: {e.response.text}",
            }

        succeeded = intent.get("status") == "succeeded"
        return {
            "status": "captured" if succeeded else "failed",
            "gateway_reference": intent.get("id"),
            "error_message": None if succeeded else (intent.get("last_payment_error") or {}).get("message"),
        }

    # --- Stripe Terminal (card-present, server-driven / cloud-routed) ---
    # The reader is an internet-connected smart reader (e.g. WisePOS E); Stripe routes
    # the request to it — no IoT box, no JS SDK. Create a card_present PaymentIntent,
    # hand it to the reader, poll until it settles.

    async def supports_terminal(self) -> bool:
        # Cooperative override (mirrors terminal_collect): only claim for a Stripe
        # integration, else defer up the chain so other providers' overrides still apply.
        if await self._is_stripe():
            return True
        return await super().supports_terminal()

    async def terminal_collect(self, transaction, reader_reference, amount, tip=0.0) -> dict:
        if not await self._is_stripe():
            return await super().terminal_collect(transaction, reader_reference, amount, tip)

        await transaction.fetch_related("currency")
        currency = transaction.currency.name.lower() if transaction.currency else "usd"
        amount_cents = int(round((float(amount or 0) + float(tip or 0)) * 100))

        try:
            intent = await self._stripe_request(
                "POST",
                "/v1/payment_intents",
                data={
                    "amount": amount_cents,
                    "currency": currency,
                    "payment_method_types[]": "card_present",
                    "capture_method": "automatic",
                    "metadata[transaction_id]": str(transaction.id),
                    "metadata[transaction_ref]": transaction.reference,
                },
            )
            pi_id = intent["id"]
            transaction.gateway_reference = pi_id
            await transaction.save()

            await self._stripe_request(
                "POST",
                f"/v1/terminal/readers/{reader_reference}/process_payment_intent",
                data={"payment_intent": pi_id},
            )
        except httpx.HTTPStatusError as e:
            return {
                "status": "failed",
                "gateway_reference": locals().get("pi_id"),
                "error_message": f"Stripe Terminal error: {e.response.text}",
            }

        for _ in range(_TERMINAL_POLL_ATTEMPTS):
            try:
                pi = await self._stripe_request(
                    "GET", f"/v1/payment_intents/{pi_id}", params={"expand[]": "latest_charge"}
                )
            except httpx.HTTPStatusError as e:
                return {"status": "failed", "gateway_reference": pi_id, "error_message": e.response.text}

            status = pi.get("status")
            if status == "succeeded":
                charge = pi.get("latest_charge") or {}
                cp = (charge.get("payment_method_details") or {}).get("card_present") or {}
                return {
                    "status": "captured",
                    "gateway_reference": pi_id,
                    "payment_method_details": {"brand": cp.get("brand"), "last4": cp.get("last4")},
                    "error_message": None,
                }
            if status in ("requires_payment_method", "canceled"):
                err = (pi.get("last_payment_error") or {}).get("message") or "Card was declined or cancelled."
                return {"status": "failed", "gateway_reference": pi_id, "error_message": err}
            await asyncio.sleep(_TERMINAL_POLL_INTERVAL_S)

        return {
            "status": "failed",
            "gateway_reference": pi_id,
            "error_message": "Timed out waiting for the card at the terminal.",
        }

    async def terminal_cancel(self, reader_reference, transaction=None) -> dict:
        if not await self._is_stripe():
            return await super().terminal_cancel(reader_reference, transaction)
        try:
            await self._stripe_request("POST", f"/v1/terminal/readers/{reader_reference}/cancel_action")
        except httpx.HTTPStatusError as e:
            logger.warning("Stripe reader cancel failed: %s", e.response.text)
        return {"status": "cancelled"}

    async def terminal_list_readers(self) -> list:
        if not await self._is_stripe():
            return await super().terminal_list_readers()
        data = await self._stripe_request("GET", "/v1/terminal/readers")
        return [
            {"id": r.get("id"), "label": r.get("label"), "status": r.get("status")}
            for r in (data.get("data") or [])
        ]
