# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

import asyncio
import hashlib
import hmac
import httpx
import re
import logging
import time
from decimal import Decimal, ROUND_HALF_UP

logger = logging.getLogger(__name__)

STRIPE_API_URL = "https://api.stripe.com"

# Every request names the API version it was written against (docs.stripe.com/upgrades).
# Without it Stripe answers in the ACCOUNT's default version — which for an account opened
# today is the newest one — so a request shape that a later version removed (Endive dropped
# the `payment_method_types` parameter) fails for some merchants and not others, depending
# only on when they signed up. Bump this deliberately, after reading the changelog.
STRIPE_API_VERSION = "2026-11-18.endive"

# How long a signed webhook stays acceptable (Stripe's own libraries default to 5 minutes).
_STRIPE_WEBHOOK_TOLERANCE_S = 300

# Stripe's minor-unit rules (docs.stripe.com/currencies). Not ISO 4217: Stripe keeps
# ISK as a two-decimal value whose cents are always 00, and accepts the three-decimal
# currencies only in steps of 10 minor units.
_STRIPE_ZERO_DECIMAL = frozenset({
    "BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA", "PYG", "RWF", "UGX", "VND",
    "VUV", "XAF", "XOF", "XPF",
})
_STRIPE_THREE_DECIMAL = frozenset({"BHD", "JOD", "KWD", "OMR", "TND"})
_STRIPE_WHOLE_UNITS_AS_CENTS = frozenset({"ISK"})


def _stripe_exponent(currency: str) -> int:
    code = (currency or "").upper()
    if code in _STRIPE_ZERO_DECIMAL:
        return 0
    if code in _STRIPE_THREE_DECIMAL:
        return 3
    return 2


def _stripe_minor(amount, currency: str) -> int:
    """`amount` (major units) as the integer Stripe expects for `currency`.

    Refuses an amount Stripe cannot charge exactly instead of rounding it: a rounded charge
    differs from the document it pays, and the return's amount check would then reject the
    payment the customer already made.
    """
    code = (currency or "").upper()
    exponent = _stripe_exponent(code)
    exact = Decimal(str(amount or 0))
    minor = int((exact * (Decimal(10) ** exponent)).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    if exponent == 0 and exact != exact.to_integral_value():
        raise UserError(t("Stripe charges {currency} in whole units only, and {amount} has a "
                          "fraction.", currency=code, amount=amount))
    if code in _STRIPE_WHOLE_UNITS_AS_CENTS and minor % 100:
        raise UserError(t("Stripe charges {currency} in whole units only, and {amount} has a "
                          "fraction.", currency=code, amount=amount))
    if exponent == 3 and minor % 10:
        raise UserError(t("Stripe charges {currency} in steps of 0.010, and {amount} is not "
                          "one of them.", currency=code, amount=amount))
    return minor


def _stripe_major(minor, currency: str):
    """A Stripe minor-unit integer back in the major unit, or None when absent."""
    if not isinstance(minor, (int, float)):
        return None
    exponent = _stripe_exponent(currency)
    return round(minor / (10 ** exponent), exponent)


def _stripe_error_text(error: httpx.HTTPError) -> str:
    """What Stripe said went wrong, in its own words — never the raw response body."""
    if isinstance(error, httpx.TimeoutException):
        return t("Stripe did not respond in time. Check the payment in your Stripe "
                 "dashboard before trying again.")
    response = error.response if isinstance(error, httpx.HTTPStatusError) else None
    if response is None:
        return t("Stripe could not be reached.")
    try:
        body = response.json() or {}
    except ValueError:
        body = {}
    message = (body.get("error") or {}).get("message") if isinstance(body, dict) else None
    return message or t("Stripe refused the request (HTTP {status}).",
                        status=response.status_code)

# How long to wait for the customer to present their card at the terminal.
_TERMINAL_POLL_INTERVAL_S = 1.0
_TERMINAL_POLL_ATTEMPTS = 90


def _stripe_decline_reason(code, message):
    """Why an off-session charge did not go through, in words a customer can act on.

    `authentication_required` is singled out: the card is fine, but the bank wants the cardholder
    to approve this payment (Strong Customer Authentication — common for UK and EU cards). Treated
    as a plain decline it read as "your card failed" and was retried off-session until the
    subscription lapsed, which no retry can fix; only the customer confirming it can. The wording
    says so, and it is what the payment-failed email shows.
    """
    if code == "authentication_required":
        return t("Your bank asked you to confirm this payment. Use the payment link to approve it.")
    if code == "expired_card":
        return t("The card on file has expired.")
    if code in ("insufficient_funds", "card_declined", "do_not_honor"):
        return message or t("The card was declined.")
    return message or t("The payment could not be completed.")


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
    stripe_secret_key = Encrypted(
        description="Secret Key",
        hint="sk_test_... or sk_live_...",
        company_scoped=True,
    )
    stripe_webhook_secret = Encrypted(
        description="Webhook Signing Secret",
        hint="whsec_...",
        company_scoped=True,
    )
    stripe_ach_enabled = Boolean(
        default=False,
        description="Enable ACH Bank Debit",
        hint="Offer US bank-account (ACH) debit alongside cards. ACH is a US banking "
        "capability, not a currency — enable this only if your Stripe account has "
        "us_bank_account ACH active (US businesses). ACH charges are USD-only.",
        company_scoped=True,
    )

    async def _is_stripe(self) -> bool:
        """Check if this integration is Stripe."""
        await self.fetch_related("module")
        return self.module and self.module.identifier == "payment_stripe"

    async def _stripe_base_url(self) -> str:
        # One published host for both networks — the secret key decides which. Routed
        # through api_base_url anyway so a sandbox override still reaches this provider.
        return await self.api_base_url(STRIPE_API_URL, STRIPE_API_URL)

    async def _stripe_request(self, method: str, path: str, idempotency_key: str = None,
                              **kwargs) -> dict:
        """Make authenticated Stripe API request (form-encoded).

        `idempotency_key` is sent on every request that moves money, so a retry after a
        timeout returns the first attempt's result instead of charging or refunding twice.
        """
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {self.stripe_secret_key}"
        headers["Stripe-Version"] = STRIPE_API_VERSION
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.request(
                method,
                f"{(await self._stripe_base_url())}{path}",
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
        return await super().enable_integration()

    async def webhook_endpoint_configured(self) -> bool:
        """Stripe events are only accepted when the signing secret is set — without it
        `verify_webhook_signature` rejects everything, so there is effectively no channel."""
        if not await self._is_stripe():
            return await super().webhook_endpoint_configured()
        return bool(self.stripe_webhook_secret)

    async def verify_webhook_signature(self, payload: bytes, signature: str, headers: dict = None) -> bool:
        """Verify Stripe webhook signature using HMAC-SHA256."""
        if not await self._is_stripe():
            return await super().verify_webhook_signature(payload, signature, headers)

        if not self.stripe_webhook_secret:
            logger.warning(f"Stripe integration {self.id} has no webhook secret configured")
            return False

        try:
            # Parse signature header: t=timestamp,v1=signature
            # Several `v1` entries arrive while a signing secret is being rolled; any one
            # of them matching is a valid signature.
            timestamp = None
            candidates = []
            for item in (signature or "").split(","):
                key, _, value = item.strip().partition("=")
                if key == "t" and timestamp is None:
                    timestamp = value
                elif key == "v1" and value:
                    candidates.append(value)

            if not timestamp or not candidates:
                logger.warning("Stripe signature header missing t or v1")
                return False

            # A replayed delivery is refused once it falls outside the tolerance.
            if abs(time.time() - int(timestamp)) > _STRIPE_WEBHOOK_TOLERANCE_S:
                logger.warning("Stripe webhook timestamp too old")
                return False

            # Compute expected signature
            signed_payload = f"{timestamp}.".encode() + payload
            computed_sig = hmac.new(
                self.stripe_webhook_secret.encode(),
                signed_payload,
                hashlib.sha256,
            ).hexdigest()

            if not any(hmac.compare_digest(computed_sig, sig) for sig in candidates):
                logger.warning("Stripe webhook signature mismatch")
                return False

            return True

        except Exception as e:
            logger.warning(f"Stripe signature verification failed: {e}")
            return False

    def _stripe_method_types_for(self, method_type):
        """Map the customer's chosen method (from the per-method picker) to Stripe
        payment_method_types, so a session is locked to exactly that method. Returns None
        when no method was chosen (offer all enabled methods)."""
        if method_type == "Bank Account (ACH)":
            return ["us_bank_account"]
        if method_type == "Card":
            return ["card"]
        return None

    async def create_payment_session(self, transaction, integration_type: str = "Redirect") -> dict:
        """Create Stripe PaymentIntent or Checkout Session."""
        if not await self._is_stripe():
            return await super().create_payment_session(transaction, integration_type)

        if not self.stripe_secret_key:
            raise UserError("Stripe secret key is not configured.")

        await transaction.fetch_related("currency", "contact")
        currency = transaction.currency.name.lower() if transaction.currency else "usd"
        # In the currency's own minor unit — JPY has none, KWD has three.
        amount_cents = _stripe_minor(transaction.amount, currency)

        # Lock the session to the method the customer picked, so what they pay matches the
        # per-method surcharge we quoted (and embedded ACH shows only the bank flow).
        # None → no specific method chosen → offer all enabled methods.
        locked_methods = self._stripe_method_types_for(transaction.payment_method_type)
        if locked_methods == ["us_bank_account"] and currency != "usd":
            raise UserError("ACH bank debit is only available for USD payments.")

        # ACH always uses the redirect (Checkout) path — it handles us_bank_account +
        # Financial Connections + mandate natively. Embedded ACH (Elements) is not a
        # finished flow, so force redirect even when the integration is set to Embedded
        # JS: cards still get the embedded form, ACH takes the reliable Checkout route.
        if locked_methods == ["us_bank_account"]:
            integration_type = "Redirect"

        metadata = {
            "transaction_ref": transaction.reference,
            "transaction_id": str(transaction.id),
        }

        if integration_type == "Embedded JS":
            # PaymentIntent for Stripe Elements (embedded card form)
            intent_data = {
                "amount": amount_cents,
                "currency": currency,
                "metadata[transaction_ref]": metadata["transaction_ref"],
                "metadata[transaction_id]": metadata["transaction_id"],
            }
            if transaction.manual_capture:
                # A hold: the card is authorised now and captured (or released) later.
                intent_data["capture_method"] = "manual"
                intent_data["allowed_payment_method_types[0]"] = "card"
            elif locked_methods:
                # Elements renders only the picked method — for us_bank_account that's the
                # bank-account flow (Financial Connections) inline, not a card form.
                intent_data["allowed_payment_method_types[0]"] = locked_methods[0]
            else:
                intent_data["automatic_payment_methods[enabled]"] = "true"
            if transaction.manual_capture and transaction.save_payment_method:
                intent_data["setup_future_usage"] = "off_session"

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
                "integration_type": "Embedded JS",
                "client_config": {
                    "publishable_key": self.stripe_publishable_key,
                    "client_secret": intent["client_secret"],
                    "js_url": "https://js.stripe.com/v3/",
                },
            }

        else:
            # Checkout Session for redirect flow (hosted checkout)
            session_data = {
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

            # Which methods the hosted page offers. If the customer picked a method, lock
            # to exactly that (so the surcharge matches what they pay). Otherwise offer
            # cards + ACH (ACH only when the merchant enabled it AND currency is USD).
            # ACH settles asynchronously → the session completes as processing (Settling)
            # and settles/returns via checkout.session.async_payment_* webhooks.
            # A hold is a card authorisation: a bank debit cannot be held and taken later.
            method_types = ["card"] if transaction.manual_capture else (locked_methods or (
                ["card"]
                + (["us_bank_account"] if (await self.supports_ach() and currency == "usd") else [])
            ))
            for i, mt in enumerate(method_types):
                session_data[f"allowed_payment_method_types[{i}]"] = mt

            # The payer's Stripe customer when they have one, so every payment and saved method
            # of one payer stays on one customer; otherwise their email, for the receipt.
            customer = await self._stripe_customer_of(transaction.contact)
            if customer:
                session_data["customer"] = customer
            elif transaction.contact and transaction.contact.email:
                session_data["customer_email"] = transaction.contact.email

            # Save the payment method for future off-session charges if the customer
            # opted in (a saved us_bank_account becomes a reusable ACH mandate).
            if transaction.save_payment_method:
                session_data["payment_intent_data[setup_future_usage]"] = "off_session"
                if not customer:
                    session_data["customer_creation"] = "always"

            # A hold: Checkout authorises the card (with 3-D Secure when the bank asks) and
            # leaves the PaymentIntent in `requires_capture`. The session says so in its own
            # metadata, because its completion event reads "unpaid" — which on any other
            # session means a bank debit still in flight.
            if transaction.collect_billing_details:
                # The payer's billing address — the place of supply tax is charged by — and
                # their tax ID, typed on Stripe's page and read back by `billing_details`.
                # Collecting a tax ID needs a Customer to hold it.
                session_data["billing_address_collection"] = "required"
                if transaction.save_payment_method:
                    session_data["tax_id_collection[enabled]"] = "true"

            # The PaymentIntent behind the session carries our reference too: its own events
            # (payment_intent.succeeded, and the charge, refund and dispute events after it)
            # name the intent, not the session, and this is how they find the transaction.
            session_data["payment_intent_data[metadata][transaction_ref]"] = metadata["transaction_ref"]
            session_data["payment_intent_data[metadata][transaction_id]"] = metadata["transaction_id"]
            if transaction.manual_capture:
                session_data["payment_intent_data[capture_method]"] = "manual"
                session_data["metadata[capture]"] = "manual"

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
                "integration_type": "Redirect",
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
            # Delayed-notification (ACH) Checkout: the debit settles/returns after the
            # session completes, reported by these async events.
            "checkout.session.async_payment_succeeded": "captured",
            "checkout.session.async_payment_failed": "returned",
            "charge.refunded": "refunded",
            "charge.refund.updated": "refunded",
            "refund.created": "refunded",
            "refund.updated": "refunded",
            "refund.failed": "refunded",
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
            elif payment_method_type == "us_bank_account":
                bank = pm.get("us_bank_account", {})
                payment_method_details = {
                    "bank_name": bank.get("bank_name"),
                    "last4": bank.get("last4"),
                    "account_type": bank.get("account_type"),
                }

        # --- ACH lifecycle overlay ---
        # A us_bank_account debit settles asynchronously (docs.stripe.com/payments/
        # ach-direct-debit): payment_intent.processing = in flight (Settling),
        # payment_intent.succeeded = settled (Captured). A failure BEFORE settlement
        # arrives as payment_intent.payment_failed / charge.failed; a return AFTER
        # settlement arrives as charge.dispute.created (Stripe raises a dispute on the
        # bank-debit charge). Both reverse the optimistically-recorded payment.
        is_dispute = event_type == "charge.dispute.created"
        # charge.dispute.created also fires for CARD chargebacks — only treat it as an
        # ACH return when the disputed charge is a bank debit.
        dispute_is_ach = is_dispute and (data_obj.get("payment_method_details") or {}).get(
            "type"
        ) == "us_bank_account"
        # A Checkout Session that completes as "unpaid" is a delayed-notification (ACH)
        # payment in flight (a card completes "paid"). Key off payment_status, NOT
        # session.payment_method_types — that lists the OFFERED methods, so a card paid
        # through a card+ACH session would false-positive.
        # A Checkout session opened to HOLD a card (metadata capture=manual) also completes
        # "unpaid": its PaymentIntent is authorised and waits for capture.
        is_hold = (data_obj.get("metadata") or {}).get("capture") == "manual"
        if is_hold and event_type == "checkout.session.completed":
            status = "authorized"
        checkout_async = (
            event_type == "checkout.session.completed"
            and data_obj.get("payment_status") == "unpaid"
            and not is_hold
        )
        # Reliable ACH signals only:
        #  - payment_method_details.type is the confirmed method (charge events);
        #  - a SINGLE-method us_bank_account list is our own server-created ACH
        #    PaymentIntent (an offered card+ACH Checkout list has 2 entries, so it
        #    won't false-positive a card);
        #  - the async Checkout events fire solely for delayed methods.
        is_ach = (
            payment_method_type == "us_bank_account"
            or data_obj.get("payment_method_types") == ["us_bank_account"]
            or event_type
            in ("checkout.session.async_payment_succeeded", "checkout.session.async_payment_failed")
            or checkout_async
            or dispute_is_ach
        )
        return_code = None
        return_reason = None
        error_message = None

        if is_ach and event_type == "payment_intent.processing":
            status = "settling"
        elif checkout_async:
            # ACH submitted via Checkout; settlement/return arrive via the async webhooks.
            status = "settling"
        elif is_ach and event_type in (
            "payment_intent.payment_failed",
            "charge.failed",
            "checkout.session.async_payment_failed",
        ):
            # ACH failure/return — reverses the optimistically-recorded (Settling) debit.
            status = "returned"
            return_code, return_reason = self._stripe_map_ach_return(data_obj)
        elif dispute_is_ach:
            # Post-settlement bank return surfaces as a dispute on the debit charge.
            status = "returned"
            return_code, return_reason = self._stripe_map_ach_dispute(data_obj.get("reason"))

        # Carry the method so the backbone flags the transaction as ACH (→ in-transit
        # posting) even when the event object didn't expand payment_method_details.
        if is_ach and not payment_method_type:
            payment_method_type = "us_bank_account"

        if status == "failed":
            error_message = (data_obj.get("last_payment_error") or {}).get("message")

        # Refunds are reported one by one, by Stripe's own id, so each is booked once and a
        # refund that later fails is reversed. charge.refunded carries the charge, so its
        # refunds are listed from the API; the refund events carry one refund each. (The
        # charge's running total used to be booked as an unnamed refund, and the same refund
        # was booked again when its own event named it.)
        refunds = None
        if event_type == "charge.refunded":
            refunds = await self._stripe_refunds_of_charge(data_obj.get("id"))
        elif event_type in ("charge.refund.updated", "refund.created", "refund.updated", "refund.failed"):
            refunds = [self._stripe_refund_report(data_obj)]

        # A card dispute, as it moves: the money withdrawn (Open), reinstated (Won) or gone
        # (Lost). An inquiry (`warning_*`) takes no money and books nothing.
        dispute = None
        if event_type.startswith("charge.dispute.") and not dispute_is_ach:
            dispute = self._stripe_dispute_report(event_type, data_obj)
            status = "pending"

        # A paid Checkout session is done being a session: what follows (refunds, disputes)
        # names its PaymentIntent, so the transaction is rebound to the intent here, as the
        # customer's return already does. A session still in flight (a bank debit, a hold) keeps
        # its own id, which its later session events carry.
        gateway_reference = None
        if event_type == "checkout.session.completed" and data_obj.get("payment_status") == "paid":
            intent = data_obj.get("payment_intent")
            gateway_reference = intent.get("id") if isinstance(intent, dict) else intent

        return {
            "status": status,
            "refunds": refunds,
            "dispute": dispute,
            "gateway_reference": gateway_reference,
            # Our own reference, from the metadata we put on the session or intent: finds a
            # transaction whose provider id we never learned (a charge that timed out).
            "merchant_reference": (data_obj.get("metadata") or {}).get("transaction_ref"),
            "transaction_reference": self._stripe_txn_reference(event_type, data_obj),
            "gateway_status": event_type,
            "error_message": error_message,
            "payment_method_type": payment_method_type,
            "payment_method_details": payment_method_details,
            "return_code": return_code,
            "return_reason": return_reason,
        }

    def _stripe_refund_report(self, refund: dict) -> dict:
        """One Stripe refund, as the shared layer books it."""
        return {
            "reference": refund.get("id"),
            "amount": _stripe_major(refund.get("amount"), refund.get("currency") or ""),
            # succeeded / pending / requires_action / failed / canceled
            "status": refund.get("status") or "succeeded",
        }

    async def _stripe_refunds_of_charge(self, charge_id) -> list:
        """Every refund of a charge, from the API — a charge event does not carry them."""
        if not charge_id:
            return []
        listed = await self._stripe_request(
            "GET", "/v1/refunds", params=[("charge", charge_id), ("limit", "100")])
        return [self._stripe_refund_report(refund) for refund in listed.get("data") or []]

    def _stripe_dispute_report(self, event_type: str, dispute: dict) -> dict | None:
        """What a card dispute event means for the money, or None for an inquiry (no money
        moves) or an event that changes nothing."""
        state = dispute.get("status") or ""
        if state.startswith("warning_"):
            return None
        if event_type == "charge.dispute.funds_reinstated" or (
                event_type == "charge.dispute.closed" and state == "won"):
            outcome = "Won"
        elif event_type == "charge.dispute.closed" and state == "lost":
            outcome = "Lost"
        elif event_type in ("charge.dispute.created", "charge.dispute.funds_withdrawn"):
            outcome = "Open"
        else:
            return None
        return {
            "reference": dispute.get("id"),
            "amount": _stripe_major(dispute.get("amount"), dispute.get("currency") or ""),
            "fee": self._stripe_dispute_fee(dispute),
            # The fee is charged in the account's settlement currency.
            "fee_currency": next((
                (bt.get("currency") or "").upper() for bt in dispute.get("balance_transactions") or []
                if bt.get("fee")), None),
            "status": outcome,
        }

    def _stripe_dispute_fee(self, dispute: dict) -> float:
        """The chargeback dispute fee from a Stripe dispute's balance transactions
        (`fee` is in the balance transaction's minor unit; Stripe reports it as a positive
        fee on the dispute balance transaction). 0.0 if none is present."""
        total = 0.0
        for bt in (dispute.get("balance_transactions") or []):
            fee = bt.get("fee")
            if fee:
                total += _stripe_major(abs(fee), bt.get("currency") or dispute.get("currency"))
        return round(total, 3)

    def _stripe_txn_reference(self, event_type: str, data_obj: dict) -> str:
        """Our stored gateway_reference is the PaymentIntent id (pi_) or Checkout
        Session id (cs_). PaymentIntent/Checkout events carry that as the object id;
        charge.* and dispute.* events carry ch_/dp_ ids instead, so fall back to the
        object's payment_intent field."""
        obj_id = data_obj.get("id")
        if obj_id and (obj_id.startswith("pi_") or obj_id.startswith("cs_")):
            return obj_id
        return data_obj.get("payment_intent") or obj_id

    def _stripe_map_ach_return(self, data_obj: dict) -> tuple:
        """Resolve a NACHA return code + reason from a Stripe ACH failure object
        (PaymentIntent.last_payment_error / Charge.failure_code)."""
        last_error = data_obj.get("last_payment_error") or {}
        code = (
            last_error.get("decline_code")
            or last_error.get("code")
            or data_obj.get("failure_code")
            or ""
        )
        mapped = self._STRIPE_ACH_RETURN_CODES.get(code)
        if mapped:
            return mapped
        # Unknown reason: record a generic (soft) return with the raw message so the
        # mandate is not wrongly revoked.
        reason = last_error.get("message") or data_obj.get("failure_message") or "Bank returned the debit"
        return "R01", reason[:255]

    # Stripe dispute `reason` values seen on ACH returns → NACHA codes. Unauthorized
    # reasons map to hard codes (revoke the mandate); the rest are soft (retryable).
    _STRIPE_DISPUTE_RETURN_CODES = {
        "insufficient_funds": ("R01", "Insufficient funds"),
        "bank_cannot_process": ("R01", "Bank cannot process"),
        "check_returned": ("R01", "Payment returned"),
        "incorrect_account_details": ("R03", "No account / unable to locate"),
        "debit_not_authorized": ("R10", "Customer advises not authorized"),
        "customer_initiated": ("R10", "Customer advises not authorized"),
    }

    def _stripe_map_ach_dispute(self, reason: str) -> tuple:
        """Resolve a NACHA return code + reason from a Stripe dispute `reason`."""
        return self._STRIPE_DISPUTE_RETURN_CODES.get(
            reason or "", ("R01", f"Bank return ({reason or 'unknown'})")
        )

    async def process_return(self, request_data: dict, transaction=None) -> dict:
        """Handle the customer's return from Stripe — Checkout (session) or Elements
        (PaymentIntent).

        BOTH shapes are resolved here, against the API. The embedded flow used to return
        "pending" and wait for a webhook, which meant an instance with no webhook endpoint
        configured (the default — the signing secret is blank until someone sets it up) left
        every embedded payment Pending forever: money taken, no Payment posted, the order
        never confirmed, and nothing to indicate it. The webhook remains the async backstop
        for events that have no return (settlement, disputes, refunds), and
        `process_gateway_response` is idempotent, so a webhook arriving after this is a
        no-op rather than a double post.
        """
        if not await self._is_stripe():
            return await super().process_return(request_data, transaction)

        # The object to read is the one THIS attempt created — a Checkout session (`cs_`) or
        # a PaymentIntent (`pi_`) — stored when the session was made. Stripe also appends
        # `session_id` / `payment_intent` to the return URL, but that is the browser's copy:
        # reading whatever id the query named let a genuine $1 payment be replayed onto a
        # $5,000 attempt. It is never the source; a mismatch is only worth a log line.
        reference = (transaction.gateway_reference if transaction else None) or ""
        presented = request_data.get("session_id") or request_data.get("payment_intent")
        if presented and reference and presented != reference:
            logger.warning(
                "Stripe return for %s named %s; reading the stored %s instead",
                transaction.reference, presented, reference,
            )
        return await self._stripe_resolve(reference)

    def _stripe_held(self, obj: dict, amount_key: str) -> dict:
        """What Stripe holds for this object, for the generic verification: the amount (in
        the major unit), its currency, our reference from its metadata, and its id."""
        return {
            "amount": _stripe_major(obj.get(amount_key), obj.get("currency")),
            "currency": (obj.get("currency") or "").upper() or None,
            "merchant_reference": (obj.get("metadata") or {}).get("transaction_ref"),
            "gateway_object": obj.get("id"),
        }

    async def _stripe_resolve(self, reference: str) -> dict:
        """Read the stored session or intent and map it. Shared by the customer's return
        and the reconciliation sweep, so both read a payment the same way."""
        if reference.startswith("cs_"):
            session = await self._stripe_request(
                "GET",
                f"/v1/checkout/sessions/{reference}",
                params=[("expand[]", "payment_intent.latest_charge")],
            )
            held = self._stripe_held(session, "amount_total")
            pi = session.get("payment_intent")
            pi_status = pi.get("status") if isinstance(pi, dict) else None
            pi_id = pi.get("id") if isinstance(pi, dict) else pi

            if session.get("payment_status") == "paid" or pi_status == "succeeded":
                reversal = self._stripe_charge_reversal(pi)
                if reversal:
                    return {"status": "returned", "gateway_reference": pi_id, **held, **reversal}
                return {"status": "captured", "gateway_reference": pi_id, **held}

            if isinstance(pi, dict):
                # Everything else — still processing, declined, cancelled — reads the same
                # way as the embedded flow. This used to collapse to a bare "pending"
                # unless the intent was `processing`, so a Checkout bank debit that the
                # bank REJECTED reported pending forever: it stayed in Settling with its
                # Payment posted and the invoice reading paid, and the sweep had nothing
                # to act on. Mapping it properly makes the failure reverse.
                mapped = {**self._stripe_map_intent(pi, pi_id), **held}
                if mapped["status"] in ("failed", "cancelled"):
                    return mapped
                # Not final yet: keep the SESSION id as the reference, because the async
                # ACH settlement/return webhooks key on it. Rebinding to the intent here
                # would orphan those events.
                mapped.pop("gateway_reference", None)
                return mapped

            return {"status": "pending", "gateway_reference": pi_id, **held}

        if reference.startswith("pi_"):
            # Elements (embedded) flow. The intent's own status is the authority — never the
            # `redirect_status` in the URL, which the customer controls.
            intent = await self._stripe_request(
                "GET", f"/v1/payment_intents/{reference}", params=[("expand[]", "latest_charge")]
            )
            return {**self._stripe_map_intent(intent, reference), **self._stripe_held(intent, "amount")}

        return {"status": "pending"}

    def _stripe_charge_reversal(self, intent) -> dict | None:
        """A NACHA return / SEPA chargeback on an already-settled debit, if there is one.

        A settled bank debit can still be pulled back by the customer's bank days later;
        Stripe surfaces that as a dispute on the charge, and the intent itself stays
        `succeeded`. Reporting only the intent status would keep saying "captured" for money
        that has gone back — the ACH outcome with no return trip of its own, which on an
        instance without webhooks reads as cash received and is never reversed.
        """
        if not isinstance(intent, dict):
            return None
        charge = intent.get("latest_charge")
        if not isinstance(charge, dict) or not charge.get("disputed"):
            return None
        dispute = charge.get("dispute")
        reason = dispute.get("reason") if isinstance(dispute, dict) else None
        code, text = self._stripe_map_ach_dispute(reason)
        return {"return_code": code, "return_reason": text}

    def _stripe_map_intent(self, intent: dict, reference: str = None) -> dict:
        """Map a PaymentIntent to our transaction status. Shared by the customer return and
        the reconciliation sweep so both read a payment the same way."""
        intent_status = intent.get("status")
        methods = intent.get("payment_method_types") or []
        base = {
            "gateway_reference": intent.get("id") or reference,
            "payment_method_type": methods[0] if methods else None,
        }

        if intent_status == "succeeded":
            reversal = self._stripe_charge_reversal(intent)
            if reversal:
                return {**base, "status": "returned", **reversal}
            return {**base, "status": "captured"}
        # A bank debit confirms as `processing`: submitted, in-transit, not captured.
        if intent_status == "processing":
            return {**base, "status": "settling"}
        # A hold: authorised, waiting to be captured (or cancelled) — until `capture_before`.
        if intent_status == "requires_capture":
            return {**base, "status": "authorized",
                    "authorized_until": self._stripe_capture_before(intent)}
        # Cancelled — the customer abandoned it, its session expired, or we released it — is
        # read exactly as `payment_intent.canceled` is (`_EVENT_STATUS`). Read here as failed, the
        # same payment came out Failed or Cancelled depending on whether the customer's return or
        # Stripe's notice arrived first, and the page they landed on said "declined" or "nothing
        # was charged" by chance.
        if intent_status == "canceled":
            return {**base, "status": "cancelled", "error_message": t("The payment was cancelled.")}
        # Back to requires_payment_method WITH an error means the confirmation was declined.
        # Without one it is simply un-confirmed (the customer returned without paying), which
        # is not a failure — leave it pending rather than killing a retryable transaction.
        last_error = intent.get("last_payment_error") or {}
        if intent_status == "requires_payment_method" and last_error:
            return {
                **base,
                "status": "failed",
                "error_message": last_error.get("message") or "The payment was declined.",
            }
        return {**base, "status": "pending"}

    def _stripe_capture_before(self, intent: dict):
        """When Stripe drops an uncaptured authorisation (the charge's
        `payment_method_details.card.capture_before`), or None when the intent was not expanded
        far enough to say."""
        charge = intent.get("latest_charge")
        if not isinstance(charge, dict):
            return None
        stamp = ((charge.get("payment_method_details") or {}).get("card") or {}).get("capture_before")
        if not isinstance(stamp, (int, float)):
            return None
        from datetime import datetime, timezone
        # Naive UTC, as every stored timestamp is.
        return datetime.fromtimestamp(stamp, tz=timezone.utc).replace(tzinfo=None)

    async def _stripe_intent_id(self, transaction) -> str | None:
        """The PaymentIntent behind `transaction`: its stored reference when that is one, else
        the intent of the Checkout session it stored."""
        reference = transaction.gateway_reference or ""
        if reference.startswith("cs_"):
            session = await self._stripe_request("GET", f"/v1/checkout/sessions/{reference}")
            intent = session.get("payment_intent")
            return intent.get("id") if isinstance(intent, dict) else intent
        return reference or None

    async def supports_manual_capture(self) -> bool:
        if await self._is_stripe():
            return True
        return await super().supports_manual_capture()

    async def capture_authorization(self, transaction, amount: float) -> dict:
        """Capture `amount` of the held PaymentIntent (Stripe releases the rest)."""
        if not await self._is_stripe():
            return await super().capture_authorization(transaction, amount)
        if not self.stripe_secret_key:
            raise UserError("Stripe secret key is not configured.")
        intent_id = await self._stripe_intent_id(transaction)
        if not intent_id:
            return {"status": "failed", "gateway_reference": None,
                    "error_message": t("No Stripe PaymentIntent found for this payment.")}
        await transaction.fetch_related("currency")
        currency = transaction.currency.name if transaction.currency else "usd"
        minor = _stripe_minor(amount, currency)
        try:
            intent = await self._stripe_request(
                "POST", f"/v1/payment_intents/{intent_id}/capture",
                data={"amount_to_capture": minor, "expand[0]": "latest_charge.balance_transaction"},
                # One capture per transaction and amount: a retry after a timeout gets the
                # first answer back rather than an error, or a second capture.
                idempotency_key=f"{transaction.reference}-capture-{minor}",
            )
        except httpx.HTTPStatusError as e:
            return await self._stripe_hold_outcome(intent_id, e)
        if intent.get("status") == "succeeded":
            return {"status": "captured", "gateway_reference": intent.get("id"),
                    "fee": self._stripe_fee_from_intent(intent), "error_message": None}
        return {"status": "failed", "gateway_reference": intent.get("id"),
                "error_message": t("Stripe did not capture the payment (it is {status}).",
                                   status=intent.get("status"))}

    async def void_authorization(self, transaction) -> dict:
        """Cancel the held PaymentIntent, which releases the amount on the customer's card."""
        if not await self._is_stripe():
            return await super().void_authorization(transaction)
        if not self.stripe_secret_key:
            raise UserError("Stripe secret key is not configured.")
        intent_id = await self._stripe_intent_id(transaction)
        if not intent_id:
            # The session never produced an intent: there is nothing held to release.
            return {"status": "cancelled", "error_message": None}
        try:
            await self._stripe_request(
                "POST", f"/v1/payment_intents/{intent_id}/cancel",
                idempotency_key=f"{transaction.reference}-void",
            )
        except httpx.HTTPStatusError as e:
            return await self._stripe_hold_outcome(intent_id, e)
        return {"status": "cancelled", "error_message": None}

    async def _stripe_hold_outcome(self, intent_id, error) -> dict:
        """Stripe refused a capture or release. Read the intent back: it may already be
        cancelled (the hold lapsed, or was released) or already captured, which are answers,
        not failures."""
        try:
            intent = await self._stripe_request("GET", f"/v1/payment_intents/{intent_id}")
        except httpx.HTTPError:
            intent = {}
        if intent.get("status") == "canceled":
            return {"status": "cancelled", "gateway_reference": intent_id,
                    "error_message": t("The hold had already been released.")}
        if intent.get("status") == "succeeded":
            return {"status": "captured", "gateway_reference": intent_id, "error_message": None}
        return {"status": "failed", "gateway_reference": intent_id,
                "error_message": _stripe_error_text(error)}

    async def fetch_transaction_status(self, transaction) -> dict:
        """Authoritative current state, by whichever reference the flow stored: a Checkout
        session (`cs_`, redirect + all ACH) or a PaymentIntent (`pi_`, Elements)."""
        if not await self._is_stripe():
            return await super().fetch_transaction_status(transaction)

        reference = transaction.gateway_reference or ""
        if reference.startswith(("cs_", "pi_")):
            # Identical resolution to the customer's return — one reading of one object.
            return await self._stripe_resolve(reference)
        if transaction.is_off_session and not reference:
            return await self._stripe_find_off_session(transaction)
        return {"status": "unknown"}

    async def _stripe_find_off_session(self, transaction) -> dict:
        """An off-session charge Stripe never answered (a timeout): look for the intent it may
        have created, by the reference we put in its metadata. Found → read as any intent is.
        Not found → it never reached Stripe, so nothing was charged and it is a failed attempt."""
        found = await self._stripe_request(
            "GET", "/v1/payment_intents/search",
            params=[("query", f"metadata['transaction_ref']:'{transaction.reference}'"),
                    ("expand[]", "data.latest_charge")],
        )
        intents = found.get("data") or []
        if not intents:
            return {"status": "failed", "gateway_reference": None,
                    "error_message": t("The charge never reached Stripe, so nothing was taken.")}
        intent = intents[0]
        return {**self._stripe_map_intent(intent, intent.get("id")), **self._stripe_held(intent, "amount")}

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
            payment_intent = await self._stripe_intent_id(transaction)
            if not payment_intent:
                return {
                    "success": False,
                    "error_message": "No Stripe PaymentIntent found for this transaction.",
                }

            refund_data = {"payment_intent": payment_intent}
            minor = None
            if amount:
                await transaction.fetch_related("currency")
                currency = transaction.currency.name if transaction.currency else "usd"
                minor = _stripe_minor(amount, currency)
                refund_data["amount"] = minor

            # One key per refund of the transaction: a retry after a timeout gets the first
            # attempt's refund back rather than returning the money twice, and the next
            # refund — even one of the same amount — is a new one.
            refund = await self._stripe_request(
                "POST",
                "/v1/refunds",
                data=refund_data,
                idempotency_key=await transaction.refund_idempotency_key(),
            )

            return {
                "success": True,
                "refund_reference": refund["id"],
            }
        except httpx.HTTPError as e:
            return {
                "success": False,
                "error_message": t("Stripe refund failed: {reason}", reason=_stripe_error_text(e)),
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

    async def _stripe_customer_of(self, contact):
        """The Stripe customer `contact`'s saved payment methods on this integration belong to
        (the newest), or None when they have none."""
        if contact is None or not contact.id:
            return None
        tokens = await get_model("PaymentToken").filter(
            contact=contact.id, integration=self.id, state="Active").order_by("id DESC").all()
        for token in tokens:
            customer = (token.payment_method_details or {}).get("stripe_customer")
            if customer:
                return customer
        return None

    async def create_setup_session(self, contact, company, return_url: str, cancel_url: str = None,
                                   collect_billing_details: bool = False) -> dict:
        """Open a Stripe Checkout session in setup mode — saves a card with no
        charge. Stripe hosts the card form, so no client-side JS is needed."""
        if not await self._is_stripe():
            extra = {"collect_billing_details": True} if collect_billing_details else {}
            return await super().create_setup_session(contact, company, return_url, cancel_url,
                                                      **extra)
        if not self.stripe_secret_key:
            raise UserError("Stripe secret key is not configured.")

        # Return with the session id so finalize can resolve the saved method.
        sep = "&" if "?" in (return_url or "") else "?"
        success_url = f"{return_url}{sep}session_id={{CHECKOUT_SESSION_ID}}"
        session_data = {
            "mode": "setup",
            "allowed_payment_method_types[0]": "card",
            "success_url": success_url,
            "cancel_url": cancel_url or return_url,
        }
        # A second card for a payer joins the customer their first is on (#365: it made a new
        # customer each time, splitting one payer's cards, payments and tax IDs across several).
        customer = await self._stripe_customer_of(contact)
        if customer:
            session_data["customer"] = customer
        else:
            session_data["customer_creation"] = "always"
            if contact and contact.email:
                session_data["customer_email"] = contact.email
        if collect_billing_details:
            # Setup mode takes a billing address but not a tax ID (Checkout collects tax IDs
            # only on a payment or subscription session).
            session_data["billing_address_collection"] = "required"

        session = await self._stripe_request("POST", "/v1/checkout/sessions", data=session_data)
        return {"redirect_url": session["url"], "reference": session["id"]}

    async def finalize_setup_session(self, session_reference: str, contact, company) -> dict:
        """Resolve the saved card + customer from a completed setup Checkout
        session so a PaymentToken can be created. (Removed by mistake once, which left every
        card saved through Stripe unstored without an error: #373.)"""
        if not await self._is_stripe():
            return await super().finalize_setup_session(session_reference, contact, company)
        if not session_reference:
            return {}

        session = await self._stripe_request("GET", f"/v1/checkout/sessions/{session_reference}")
        setup_intent_id = session.get("setup_intent")
        customer_id = session.get("customer")
        if not setup_intent_id:
            return {}
        si = await self._stripe_request("GET", f"/v1/setup_intents/{setup_intent_id}")
        payment_method_id = si.get("payment_method")
        customer_id = customer_id or si.get("customer")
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
                "stripe_customer": customer_id,
            },
        }

    async def billing_details(self, session_reference: str) -> dict:
        """The billing address and tax IDs of the Stripe Customer behind a Checkout session
        (`cs_…`) or a PaymentIntent (`pi_…`).

        Read from the CUSTOMER, not the session: the customer is what keeps them — Checkout saves
        what its page collected onto the customer it creates, and a change made later (in
        Stripe, or by an API payment that never opened a page) is there too. A session whose
        customer holds nothing falls back to what the session's page collected."""
        if not await self._is_stripe():
            return await super().billing_details(session_reference)
        if not session_reference:
            return {}
        collected = {}
        if session_reference.startswith("cs_"):
            session = await self._stripe_request(
                "GET", f"/v1/checkout/sessions/{session_reference}")
            customer_id = session.get("customer")
            collected = session.get("customer_details") or {}
        elif session_reference.startswith("pi_"):
            intent = await self._stripe_request("GET", f"/v1/payment_intents/{session_reference}")
            customer_id = intent.get("customer")
        else:
            return {}
        if isinstance(customer_id, dict):
            customer_id = customer_id.get("id")
        customer = {}
        if customer_id:
            customer = await self._stripe_request(
                "GET", f"/v1/customers/{customer_id}", params={"expand[]": "tax_ids"})
        address = customer.get("address") or {}
        tax_ids = (customer.get("tax_ids") or {}).get("data") or []
        name = customer.get("name")
        if not address and not tax_ids:
            address = collected.get("address") or {}
            tax_ids = collected.get("tax_ids") or []
            name = collected.get("name")
        if not address and not tax_ids:
            return {}
        return {
            "name": name or None,
            "line1": address.get("line1") or None,
            "line2": address.get("line2") or None,
            "city": address.get("city") or None,
            "state": address.get("state") or None,
            "postal_code": address.get("postal_code") or None,
            "country": (address.get("country") or "").upper() or None,
            "tax_ids": [{"type": tax_id.get("type"), "value": tax_id.get("value"),
                         "verification": (tax_id.get("verification") or {}).get("status")}
                        for tax_id in tax_ids if tax_id.get("value")],
        }

    async def set_customer_tax_id(self, customer_reference, tax_id_type: str, value: str,
                                  contact=None, recheck_failed=True) -> dict:
        """Register the tax ID on the Stripe Customer, which checks it against the authority's
        register (VIES for an EU VAT number, HMRC for a UK one) and reports the result on the
        tax ID's `verification.status`. A number Stripe refuses outright (not a valid number of
        that kind) is reported as `unverified`; an existing number whose check failed or could not be
        made (`unverified`, `unavailable`) is registered again, which checks it again — only with
        `recheck_failed`: reading an earlier check back must see its refusal, not restart it."""
        if not await self._is_stripe():
            return await super().set_customer_tax_id(customer_reference, tax_id_type, value,
                                                     contact=contact, recheck_failed=recheck_failed)
        if not self.stripe_secret_key:
            raise UserError("Stripe secret key is not configured.")
        wanted = re.sub(r"[\s.\-]", "", value or "").upper()
        customer_id = customer_reference
        if not customer_id:
            data = {}
            if contact is not None:
                if contact.name:
                    data["name"] = contact.name
                if contact.email:
                    data["email"] = contact.email
            customer_id = (await self._stripe_request("POST", "/v1/customers", data=data))["id"]

        held = None
        listed = await self._stripe_request(
            "GET", f"/v1/customers/{customer_id}/tax_ids", params={"limit": 100})
        for tax_id in listed.get("data") or []:
            same = (tax_id.get("type") == tax_id_type
                    and re.sub(r"[\s.\-]", "", tax_id.get("value") or "").upper() == wanted)
            status = (tax_id.get("verification") or {}).get("status")
            if same and held is None and (not recheck_failed
                                          or status not in ("unavailable", "unverified")):
                held = tax_id
                continue
            await self._stripe_request(
                "DELETE", f"/v1/customers/{customer_id}/tax_ids/{tax_id['id']}")
        if held is None and wanted:
            try:
                held = await self._stripe_request(
                    "POST", f"/v1/customers/{customer_id}/tax_ids",
                    data={"type": tax_id_type, "value": wanted})
            except httpx.HTTPStatusError as e:
                if e.response is not None and e.response.status_code == 400:
                    # Not a valid number of that kind: Stripe refuses to hold it at all.
                    return {"customer": customer_id, "type": tax_id_type, "value": wanted,
                            "verification": "unverified"}
                raise
        if held is None:
            return {"customer": customer_id, "type": tax_id_type, "value": wanted,
                    "verification": None}
        return {"customer": customer_id, "type": held.get("type"), "value": held.get("value"),
                "verification": (held.get("verification") or {}).get("status")}

    async def charge_saved_token(self, transaction, token, amount: float) -> dict:
        """Charge a saved Stripe payment method off-session (confirmed immediately)."""
        if not await self._is_stripe():
            return await super().charge_saved_token(transaction, token, amount)

        await transaction.fetch_related("currency")
        currency = transaction.currency.name.lower() if transaction.currency else "usd"
        amount_cents = _stripe_minor(amount, currency)
        customer_id = (token.payment_method_details or {}).get("stripe_customer")

        data = {
            "amount": amount_cents,
            "currency": currency,
            "payment_method": token.token_reference,
            "off_session": "true",
            "confirm": "true",
            "metadata[transaction_id]": str(transaction.id),
            "metadata[transaction_ref]": transaction.reference,
            # Expand the settled charge's balance transaction so we get Stripe's
            # processing fee (in the account's settlement currency) back on the
            # same call — it's booked as an expense so cash lands net, not gross.
            "expand[0]": "latest_charge.balance_transaction",
        }
        if customer_id:
            data["customer"] = customer_id

        try:
            intent = await self._stripe_request(
                "POST", "/v1/payment_intents", data=data,
                idempotency_key=transaction.idempotency_key or f"{transaction.reference}-charge",
            )
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            if code in (401, 403):
                # Our key was refused: nothing was charged, and it is our setup, not the card.
                raise ConfigurationError(t(
                    "Stripe refused this company's API key ({reason}). Check the Stripe "
                    "integration's keys.", reason=_stripe_error_text(e))) from e
            if code == 429 or code >= 500:
                # No answer about the charge: it may have gone through. Pending, retried under
                # the same key (which replays the first answer), and looked up meanwhile.
                return {"status": "pending", "gateway_reference": None,
                        "error_message": _stripe_error_text(e)}
            # A decline arrives as an HTTP error carrying Stripe's error object. It used to be kept
            # as the raw response text — JSON — which is what a customer's "why did my payment
            # fail" email would have quoted.
            try:
                error = (e.response.json() or {}).get("error") or {}
            except ValueError:
                error = {}
            if error.get("type") != "card_error":
                # Not the card: Stripe refused OUR request (a reused idempotency key, a parameter
                # it does not accept) and created nothing. It is still a failed attempt, but the
                # reason is ours to fix, so it is logged as Stripe gave it rather than lost behind
                # a decline's wording.
                logger.warning("Stripe refused off-session charge %s (%s %s): %s",
                               transaction.reference, error.get("type"), error.get("code"),
                               error.get("message"))
            return {
                "status": "failed",
                "gateway_reference": (error.get("payment_intent") or {}).get("id"),
                "error_message": _stripe_decline_reason(error.get("code"), error.get("message")),
            }
        except httpx.RequestError as e:
            # A timeout or a dropped connection: the request may have reached Stripe and
            # charged the card. Not a decline — see the 5xx case above.
            return {"status": "pending", "gateway_reference": None,
                    "error_message": _stripe_error_text(e)}

        succeeded = intent.get("status") == "succeeded"
        last_error = intent.get("last_payment_error") or {}
        if succeeded:
            error_message = None
        elif intent.get("status") == "requires_action":
            error_message = _stripe_decline_reason("authentication_required", None)
        else:
            error_message = _stripe_decline_reason(last_error.get("code"), last_error.get("message"))
        return {
            "status": "captured" if succeeded else "failed",
            "gateway_reference": intent.get("id"),
            "error_message": error_message,
            "fee": self._stripe_fee_from_intent(intent) if succeeded else None,
            "fee_currency": self._stripe_fee_currency(intent) if succeeded else None,
        }

    def _stripe_fee_currency(self, intent: dict):
        """The currency Stripe's fee is in — the account's settlement currency, which is not
        the payment's for a foreign-currency charge."""
        charge = intent.get("latest_charge")
        bt = charge.get("balance_transaction") if isinstance(charge, dict) else None
        if not isinstance(bt, dict):
            return None
        return (bt.get("currency") or "").upper() or None

    async def fee_reported_later(self) -> bool:
        if not await self._is_stripe():
            return await super().fee_reported_later()
        return True

    async def fetch_transaction_fee(self, transaction) -> dict | None:
        """The fee of a capture made through Checkout or Elements, from the charge's balance
        transaction (in the account's settlement currency)."""
        if not await self._is_stripe():
            return await super().fetch_transaction_fee(transaction)
        intent_id = await self._stripe_intent_id(transaction)
        if not intent_id or not intent_id.startswith("pi_"):
            return None
        intent = await self._stripe_request(
            "GET", f"/v1/payment_intents/{intent_id}",
            params=[("expand[]", "latest_charge.balance_transaction")])
        fee = self._stripe_fee_from_intent(intent)
        if fee is None:
            return None
        return {"fee": fee, "currency": self._stripe_fee_currency(intent)}

    def _stripe_fee_from_intent(self, intent: dict):
        """Stripe's processing fee for a succeeded PaymentIntent, from the expanded
        latest_charge.balance_transaction (`fee` is integer cents). None if Stripe
        didn't return it (e.g. not yet available)."""
        charge = intent.get("latest_charge")
        if not isinstance(charge, dict):
            return None
        bt = charge.get("balance_transaction")
        if not isinstance(bt, dict) or bt.get("fee") is None:
            return None
        return _stripe_major(bt["fee"], bt.get("currency"))

    # --- ACH Direct Debit (us_bank_account, delayed settlement) ---
    # The customer links & authorizes a bank account through Stripe's hosted
    # Financial Connections flow (Checkout in setup mode); the debit is then
    # submitted off-session and settles asynchronously (webhooks confirm settlement
    # or a return). ACH is USD-only.

    # Stripe us_bank_account failure/return reasons → NACHA return codes, so the
    # transaction records a standard code and the mandate-revocation rule can key on it.
    _STRIPE_ACH_RETURN_CODES = {
        "insufficient_funds": ("R01", "Insufficient funds"),
        "account_closed": ("R02", "Account closed"),
        "no_account": ("R03", "No account / unable to locate"),
        "invalid_account_number": ("R04", "Invalid account number"),
        "debit_not_authorized": ("R10", "Customer advises not authorized"),
        "customer_dispute": ("R10", "Customer advises not authorized"),
        "bank_account_restricted": ("R16", "Account frozen"),
        "bank_account_unusable": ("R20", "Non-transaction account"),
    }

    async def supports_ach(self) -> bool:
        # ACH availability is the merchant's US-bank capability, NOT the invoice
        # currency: a non-US merchant can invoice in USD but still can't accept ACH.
        # Gate on the explicit toggle (they confirm their Stripe account has ACH active);
        # USD is enforced separately at charge time as Stripe's hard requirement.
        if await self._is_stripe():
            return bool(self.stripe_ach_enabled)
        return await super().supports_ach()

    def _stripe_ach_verification_method(self, verification_mode: str) -> str:
        return "microdeposits" if verification_mode == "micro_deposits" else "automatic"

    async def create_ach_session(self, transaction, verification_mode: str = "instant") -> dict:
        if not await self._is_stripe():
            return await super().create_ach_session(transaction, verification_mode)
        if not self.stripe_secret_key:
            raise UserError("Stripe secret key is not configured.")

        await transaction.fetch_related("currency", "contact")
        if transaction.currency and transaction.currency.name.lower() != "usd":
            raise UserError("ACH bank debit is only available for USD payments.")

        # A Stripe Customer is required to save the bank mandate for reuse.
        customer_data = {}
        if transaction.contact:
            if transaction.contact.email:
                customer_data["email"] = transaction.contact.email
            if transaction.contact.name:
                customer_data["name"] = transaction.contact.name
        customer = await self._stripe_request("POST", "/v1/customers", data=customer_data)

        session_data = {
            "mode": "setup",
            "allowed_payment_method_types[0]": "us_bank_account",
            "customer": customer["id"],
            "success_url": self._stripe_build_return_url(transaction, "success"),
            "cancel_url": self._stripe_build_return_url(transaction, "cancel"),
            "metadata[transaction_ref]": transaction.reference,
            "metadata[transaction_id]": str(transaction.id),
            "payment_method_options[us_bank_account][verification_method]": self._stripe_ach_verification_method(
                verification_mode
            ),
        }
        session = await self._stripe_request("POST", "/v1/checkout/sessions", data=session_data)

        transaction.gateway_reference = session["id"]
        await transaction.save()
        return {"redirect_url": session["url"]}

    async def confirm_ach_mandate(self, transaction, request_data: dict) -> dict:
        if not await self._is_stripe():
            return await super().confirm_ach_mandate(transaction, request_data)

        # The setup session THIS attempt created — never the `session_id` the browser
        # brought back, which would let any Stripe setup session's bank account be saved as
        # this payer's mandate.
        session_id = transaction.gateway_reference
        if not session_id or not session_id.startswith("cs_"):
            return {}

        session = await self._stripe_request("GET", f"/v1/checkout/sessions/{session_id}")
        setup_intent_id = session.get("setup_intent")
        customer_id = session.get("customer")
        if not setup_intent_id:
            return {}

        si = await self._stripe_request("GET", f"/v1/setup_intents/{setup_intent_id}")
        payment_method_id = si.get("payment_method")
        if not payment_method_id:
            return {}

        pm = await self._stripe_request("GET", f"/v1/payment_methods/{payment_method_id}")
        bank = pm.get("us_bank_account") or {}
        # succeeded → instantly verified; requires_action → micro-deposits pending.
        verified = si.get("status") == "succeeded"
        return {
            "token_reference": payment_method_id,
            "mandate_reference": setup_intent_id,
            "verification_status": "Verified" if verified else "Pending Verification",
            "payment_method_type": "ach",
            "payment_method_details": {
                "bank_name": bank.get("bank_name"),
                "last4": bank.get("last4"),
                "account_type": bank.get("account_type"),
                "stripe_customer": customer_id,
            },
        }

    async def verify_ach_micro_deposits(self, token, amounts: list) -> dict:
        if not await self._is_stripe():
            return await super().verify_ach_micro_deposits(token, amounts)

        setup_intent_id = token.mandate_reference
        if not setup_intent_id:
            return {"verified": False, "error_message": "No mandate to verify."}

        data = {}
        for i, amount in enumerate(amounts or []):
            data[f"amounts[{i}]"] = int(amount)
        try:
            si = await self._stripe_request(
                "POST", f"/v1/setup_intents/{setup_intent_id}/verify_microdeposits", data=data
            )
        except httpx.HTTPError as e:
            return {"verified": False,
                    "error_message": t("Verification failed: {reason}", reason=_stripe_error_text(e))}
        return {"verified": si.get("status") == "succeeded", "error_message": None}

    async def charge_ach(self, transaction, token, amount: float) -> dict:
        if not await self._is_stripe():
            return await super().charge_ach(transaction, token, amount)

        await transaction.fetch_related("currency")
        if transaction.currency and transaction.currency.name.lower() != "usd":
            return {"status": "failed", "gateway_reference": None,
                    "error_message": "ACH bank debit is only available for USD payments."}
        amount_cents = _stripe_minor(amount, "usd")
        customer_id = (token.payment_method_details or {}).get("stripe_customer")

        data = {
            "amount": amount_cents,
            "currency": "usd",
            "payment_method": token.token_reference,
            "allowed_payment_method_types[0]": "us_bank_account",
            "off_session": "true",
            "confirm": "true",
            "metadata[transaction_id]": str(transaction.id),
            "metadata[transaction_ref]": transaction.reference,
        }
        if customer_id:
            data["customer"] = customer_id

        try:
            intent = await self._stripe_request(
                "POST", "/v1/payment_intents", data=data,
                idempotency_key=transaction.idempotency_key or f"{transaction.reference}-ach",
            )
        except httpx.HTTPError as e:
            return {"status": "failed", "gateway_reference": None,
                    "error_message": t("Stripe ACH charge failed: {reason}",
                                       reason=_stripe_error_text(e))}

        status = intent.get("status")
        # ACH debits report "processing" while settling; some verified accounts may
        # succeed straight away.
        if status == "processing":
            mapped = "settling"
        elif status == "succeeded":
            mapped = "captured"
        else:
            mapped = "failed"
        return {
            "status": mapped,
            "gateway_reference": intent.get("id"),
            "error_message": None if mapped != "failed"
            else (intent.get("last_payment_error") or {}).get("message"),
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
        amount_cents = _stripe_minor(
            Decimal(str(amount or 0)) + Decimal(str(tip or 0)), currency)

        try:
            intent = await self._stripe_request(
                "POST",
                "/v1/payment_intents",
                idempotency_key=f"{transaction.reference}-terminal",
                data={
                    "amount": amount_cents,
                    "currency": currency,
                    "allowed_payment_method_types[0]": "card_present",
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
        except httpx.HTTPError as e:
            return {
                "status": "failed",
                "gateway_reference": transaction.gateway_reference or None,
                "error_message": t("Stripe Terminal error: {reason}", reason=_stripe_error_text(e)),
            }

        for _ in range(_TERMINAL_POLL_ATTEMPTS):
            try:
                pi = await self._stripe_request(
                    "GET", f"/v1/payment_intents/{pi_id}", params={"expand[]": "latest_charge"}
                )
            except httpx.HTTPError as e:
                return {"status": "failed", "gateway_reference": pi_id,
                        "error_message": t("Stripe Terminal error: {reason}",
                                           reason=_stripe_error_text(e))}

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
        except httpx.HTTPError as e:
            logger.warning("Stripe reader cancel failed: %s", _stripe_error_text(e))
        return {"status": "cancelled"}

    async def terminal_list_readers(self) -> list:
        if not await self._is_stripe():
            return await super().terminal_list_readers()
        data = await self._stripe_request("GET", "/v1/terminal/readers")
        return [
            {"id": r.get("id"), "label": r.get("label"), "status": r.get("status")}
            for r in (data.get("data") or [])
        ]
