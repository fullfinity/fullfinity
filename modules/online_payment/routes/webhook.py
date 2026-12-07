# SPDX-License-Identifier: Apache-2.0
"""
Payment Webhook Controller

Handles incoming webhooks from payment gateways.
Each integration has its own webhook endpoint for signature verification.
"""

import logging
from fastapi import Request
from fastapi.responses import JSONResponse

from fullfinity.engine.base import as_company, elevate_ctx, env_ctx, get_model, savepoint
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.exceptions import MissingError


logger = logging.getLogger(__name__)


class PaymentWebhookController(Controller):
    """
    Payment webhook controller.

    Webhook endpoints are public (auth="none") because they are called
    by external payment gateways. Security is enforced via signature
    verification within each integration's implementation.
    """

    _name = "payment_webhook"

    @route("/payment/webhook/{integration_id}", methods=["POST"], auth="none")
    async def handle_webhook(self, request: Request, integration_id: int):
        """
        Universal webhook endpoint for all payment integrations.

        Each integration verifies the signature using its own method.
        The webhook payload format varies by integration.

        Args:
            integration_id: Integration ID

        Headers expected (vary by integration):
            - Stripe: Stripe-Signature
            - PayPal: Paypal-Transmission-Sig
            - Razorpay: X-Razorpay-Signature
        """
        # External gateway webhook: no user (auth="none"), authenticated by the
        # provider's signature (verified per-integration below). Run as system so the
        # ACL-gated PaymentTransaction lookup/update succeed. Scoped to this request.
        elevate_ctx.set(True)
        env = env_ctx.get()
        Integration = get_model("Integration")

        integration = await Integration.filter(id=integration_id).first()
        if not integration:
            logger.warning(f"Webhook received for unknown integration: {integration_id}")
            return JSONResponse({"error": "Integration not found"}, status_code=404)

        # Get raw body for signature verification
        body = await request.body()

        # Get signature header - try common headers
        signature = (
            request.headers.get("Stripe-Signature")
            or request.headers.get("Paypal-Transmission-Sig")
            or request.headers.get("X-Razorpay-Signature")
            or request.headers.get("X-Signature")
            or request.headers.get("X-Webhook-Signature")
            or request.headers.get("Signature")
            or ""
        )

        # Verify the signature — per company. The signing secret is `company_scoped` (each
        # company plugs in its own gateway account against the one shared Integration record)
        # and this request arrives with no company in force, so a plain read resolved only the
        # company-less slot: every company's genuine webhook was refused unless its secret
        # happened to be stored with no company at all. Each company that has the integration
        # enabled is tried; the event is then applied under the company whose secret verified
        # AND that holds the transaction, so the gateway re-read and the Payment it books use
        # that company's credentials and books.
        companies = await self._verifying_companies(
            integration_id, body, signature, dict(request.headers))
        if not companies:
            logger.warning(f"Invalid or unverifiable webhook signature for integration {integration_id}")
            return JSONResponse({"error": "Invalid signature"}, status_code=401)

        # Parse payload (JSON or form-encoded)
        try:
            import json

            payload = json.loads(body)
        except Exception:
            # Fallback: try form-encoded (e.g., Mollie sends id=tr_xxx)
            try:
                from urllib.parse import parse_qs

                form_data = parse_qs(body.decode())
                payload = {k: v[0] if len(v) == 1 else v for k, v in form_data.items()}
            except Exception as e:
                logger.error(f"Failed to parse webhook payload: {e}")
                return JSONResponse({"error": "Invalid payload"}, status_code=400)

        # Extract event type from payload (common patterns)
        event_type = (
            payload.get("type")  # Stripe, Square
            or payload.get("event_type")  # PayPal
            or payload.get("event")  # Razorpay
            or payload.get("eventType")  # Authorize.net
            or "unknown"
        )

        logger.info(f"Webhook received: integration={integration_id}, event={event_type}")

        # Process the webhook (integration-specific implementation).
        #
        # A failure answers 500 — and leaves NOTHING behind. It used to answer 200 with an
        # error body, so the gateway never retried: money it had captured was never recorded
        # and the invoice stayed unpaid, with only a log line. Answering 5xx alone is not
        # enough, because a route that returns normally COMMITS its transaction, and
        # process_gateway_response saves the new state before it books the Payment — so the
        # retry would find "already Captured" and skip the booking for good. The savepoint
        # undoes the failed attempt, so the retry starts from the same state the first one did.
        # (Replaying a success is already safe: the Payment is guarded per transaction.)
        try:
            for company_id in companies:
                async with savepoint():
                    with as_company(company_id):
                        scoped = await Integration.filter(id=integration_id).bypass_cache().first()
                        applied = await self._apply_webhook(scoped, integration_id, event_type, payload)
                if applied:
                    break
            return JSONResponse({"status": "ok"})
        except Exception as e:
            logger.error(f"Webhook processing error: {e}", exc_info=True)
            return JSONResponse({"status": "error", "message": "Processing failed; please retry."},
                                status_code=500)

    async def _verifying_companies(self, integration_id, body, signature, headers):
        """Every company (in order: the one in force first, then by id) for which this event
        verifies against its own settings. Empty means refused.

        Fails closed: `False` and `NotImplementedError` (no verification) both mean refused.
        A company-less secret is inherited by every company, so it verifies for all of them —
        which is why the caller then looks for the transaction company by company.
        """
        env = env_ctx.get()
        Integration = get_model("Integration")
        company_ids = [env.company_id] if env.company_id else []
        company_ids += [
            c.id for c in await get_model("Company").filter(active=True).order_by("id ASC").all()
            if c.id != env.company_id
        ]
        verified = []
        for company_id in company_ids or [None]:
            with as_company(company_id):
                scoped = await Integration.filter(id=integration_id).bypass_cache().first()
                if not scoped or not scoped.enabled:
                    continue
                try:
                    ok = await scoped.verify_webhook_signature(body, signature, headers=headers)
                except NotImplementedError:
                    ok = False
            if ok:
                verified.append(company_id)
        return verified

    async def _apply_webhook(self, integration, integration_id, event_type, payload):
        """Map the event and apply it to its transaction. An event the integration does not
        handle, or one for a transaction we do not hold, is acknowledged (200): retrying it
        cannot change the answer.

        Returns whether the event was settled for this company — False only when it names a
        transaction this company does not hold, so the caller tries the next verified one."""
        result = await integration.process_webhook(event_type, payload)

        # Find the transaction
        gateway_ref = result.get("transaction_reference")
        if not gateway_ref:
            # Try common patterns to extract reference
            gateway_ref = self._extract_gateway_reference(payload)

        PaymentTransaction = get_model("PaymentTransaction")
        transaction = None
        if gateway_ref:
            transaction = await PaymentTransaction.find_by_gateway_reference(gateway_ref, integration_id)
        # Our own reference, when the provider echoes it back (from metadata we sent with the
        # payment). Finds a transaction whose provider id we never learned — an off-session
        # charge that timed out — or that is stored under a different object's id. The event's
        # signature was verified, so the reference is the provider's word, not the caller's.
        merchant_ref = result.get("merchant_reference")
        if transaction is None and merchant_ref:
            transaction = await PaymentTransaction.filter(
                reference=merchant_ref, integration=integration_id).first()
        if gateway_ref or transaction is not None:
            if transaction:
                await transaction.process_gateway_response(
                    status=result.get("status", "pending"),
                    # The provider may name a better handle for what follows (a paid Checkout
                    # session's PaymentIntent, which its refunds and disputes carry).
                    gateway_reference=result.get("gateway_reference") or gateway_ref,
                    gateway_status=result.get("gateway_status"),
                    error_message=result.get("error_message"),
                    payment_method_type=result.get("payment_method_type"),
                    payment_method_details=result.get("payment_method_details"),
                    raw_response=payload,
                    # ACH settlement-return codes (R01, R02, …), when the provider
                    # maps a return event.
                    return_code=result.get("return_code"),
                    return_reason=result.get("return_reason"),
                    # Processor fee (on a capture) / chargeback dispute fee (on a
                    # dispute) reported by the gateway → booked as expense.
                    fees=result.get("fees"),
                    dispute_fee=result.get("dispute_fee"),
                    # How much a refund event gave back: one refund (with the provider's id
                    # for it), or the payment's refunded total so far. Neither means all of it.
                    refund_amount=result.get("refund_amount"),
                    refund_reference=result.get("refund_reference"),
                    refunded_total=result.get("refunded_total"),
                    # Refunds one by one (each booked once by its id, reversed if it failed)
                    # and a dispute's progress, when the provider reports them that way.
                    refunds=result.get("refunds"),
                    dispute=result.get("dispute"),
                    fee_currency=result.get("fee_currency"),
                )
                logger.info(f"Transaction {transaction.reference} updated to {result.get('status')}")
                return True
            logger.info(f"No transaction for gateway reference {gateway_ref} in company {env_ctx.get().company_id}")
            return False

        return True

    def _extract_gateway_reference(self, payload: dict) -> str:
        """Extract gateway reference from webhook payload using common patterns."""
        # Try various common patterns
        data_obj = payload.get("data", {}).get("object", {})
        resource = payload.get("resource", {})
        payload_data = payload.get("payload", {})

        return (
            # Direct ID fields
            payload.get("id")
            or payload.get("payment_id")
            or payload.get("transaction_id")
            or
            # Stripe pattern
            data_obj.get("id")
            or data_obj.get("payment_intent")
            or
            # PayPal pattern
            resource.get("id")
            or
            # Razorpay pattern
            payload_data.get("payment", {}).get("entity", {}).get("id")
            or payload_data.get("payment", {}).get("entity", {}).get("order_id")
            or
            # Square pattern
            data_obj.get("payment", {}).get("id")
            or None
        )

    @route("/payment/webhook/test/{integration_id}", methods=["POST"], auth="internal")
    async def test_webhook(self, request: Request, integration_id: int):
        """
        Test webhook endpoint for development/debugging.
        Requires internal auth - for admin testing only.
        """
        env = env_ctx.get()
        Integration = get_model("Integration")

        integration = await Integration.filter(id=integration_id).first()
        if not integration:
            raise MissingError("Integration not found")

        body = await request.body()

        try:
            import json

            payload = json.loads(body)
        except:
            payload = {"raw": body.decode()}

        event_type = (
            payload.get("type")
            or payload.get("event_type")
            or payload.get("event")
            or payload.get("eventType")
            or "unknown"
        )

        return JSONResponse(
            {
                "integration_id": integration_id,
                "integration_name": integration.name,
                "event_type": event_type,
                "gateway_reference": self._extract_gateway_reference(payload),
                "payload": payload,
            }
        )
