"""
Payment Webhook Controller

Handles incoming webhooks from payment gateways.
Each integration has its own webhook endpoint for signature verification.
"""

import logging
from fastapi import Request
from fastapi.responses import JSONResponse

from fullfinity.engine.base import env_ctx, get_model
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

        # Verify signature (integration-specific implementation)
        try:
            is_valid = await integration.verify_webhook_signature(body, signature, headers=dict(request.headers))
            if not is_valid:
                logger.warning(f"Invalid webhook signature for integration {integration_id}")
                return JSONResponse({"error": "Invalid signature"}, status_code=401)
        except NotImplementedError:
            # Integration doesn't implement verification - log warning but continue
            logger.warning(f"Integration {integration_id} has no signature verification")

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

        # Process the webhook (integration-specific implementation)
        try:
            result = await integration.process_webhook(event_type, payload)

            # Find the transaction
            gateway_ref = result.get("transaction_reference")
            if not gateway_ref:
                # Try common patterns to extract reference
                gateway_ref = self._extract_gateway_reference(payload)

            if gateway_ref:
                PaymentTransaction = get_model("PaymentTransaction")
                transaction = await PaymentTransaction.find_by_gateway_reference(gateway_ref, integration_id)

                if transaction:
                    await transaction.process_gateway_response(
                        status=result.get("status", "pending"),
                        gateway_reference=gateway_ref,
                        gateway_status=result.get("gateway_status"),
                        error_message=result.get("error_message"),
                        payment_method_type=result.get("payment_method_type"),
                        payment_method_details=result.get("payment_method_details"),
                        raw_response=payload,
                    )
                    logger.info(f"Transaction {transaction.reference} updated to {result.get('status')}")
                else:
                    logger.warning(f"No transaction found for gateway reference: {gateway_ref}")

            return JSONResponse({"status": "ok"})

        except Exception as e:
            logger.error(f"Webhook processing error: {e}", exc_info=True)
            # Return 200 anyway to prevent retries for permanent failures
            return JSONResponse({"status": "error", "message": str(e)})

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
