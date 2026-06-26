from fullfinity.engine.base import *


class PaymentIntegration(Model):
    """
    Extends Integration model with online payment capabilities.
    Payment provider modules (Stripe, PayPal, etc.) further extend this via __inherit__.
    """

    __inherit__ = "Integration"

    # Payment-specific fields on Integration (for payment integrations)
    payment_state = Selection(
        choices=["Test", "Live"],
        default="Test",
        max_length=20,
        description="Payment Mode",
        hint="Test mode for development, Live mode for real payments",
    )
    payment_integration_type = Selection(
        choices=["Redirect", "Embedded JS", "QR Code"],
        default="Redirect",
        description="Integration Type",
        hint="How the payment UI is presented to customers",
    )
    payment_display_name = Char(
        max_length=100,
        description="Display Name",
        hint="Name shown to customers (defaults to integration name)",
    )
    payment_sequence = Integer(
        default=10,
        description="Sequence",
        hint="Order in which providers appear to customers (lower = first)",
    )
    payment_journal = ManyToOne(
        "Journal",
        related_name="payment_integrations",
        description="Payment Journal",
        on_delete="SET NULL",
        hint="Bank/Cash journal that captured payments from this provider post to. "
        "Falls back to the company's first Bank/Cash journal when unset.",
    )
    payment_fee_account = ManyToOne(
        "Account",
        related_name="payment_fee_integrations",
        description="Transaction Fee Account",
        on_delete="SET NULL",
        hint="Expense account for the provider's transaction fees. When set and a "
        "transaction reports a fee, the fee is posted (Dr fee / Cr bank).",
    )

    def is_payment_integration(self) -> bool:
        """Check if this integration is a payment provider."""
        return self.integration_category == "Online Payment"

    def get_payment_display_name(self) -> str:
        """Get display name for customers."""
        return self.payment_display_name or self.name or "Payment"

    async def is_payment_enabled(self) -> bool:
        """Check if payment is enabled and integration is active."""
        if not self.is_payment_integration():
            return False
        return self.enabled

    # --- Payment methods to be overridden by specific integrations ---

    async def verify_webhook_signature(self, payload: bytes, signature: str, headers: dict = None) -> bool:
        """
        Verify webhook signature from payment gateway.
        Override in payment integration modules.

        Args:
            payload: Raw request body bytes
            signature: Primary signature header value
            headers: Full request headers dict (needed by some providers like PayPal)
        """
        return True  # Default: no verification

    async def create_payment_session(self, transaction, integration_type: str = "Redirect") -> dict:
        """
        Create payment session with gateway.
        Override in payment integration modules.

        Returns:
            Dict with integration-specific data:
            - For embedded_js: {"client_config": {...}}
            - For redirect: {"redirect_url": ...}
            - For hosted_checkout: {"checkout_url": ...}
            - For qr_code: {"qr_data": ..., "qr_image_url": ...}
        """
        raise NotImplementedError(f"create_payment_session not implemented for {self.name}")

    async def process_webhook(self, event_type: str, payload: dict) -> dict:
        """
        Process webhook event from payment gateway.
        Override in payment integration modules.

        Returns:
            Dict with:
            - status: New status (pending/authorized/captured/failed/cancelled/refunded)
            - transaction_reference: Gateway reference
            - error_message: Optional error
        """
        raise NotImplementedError(f"process_webhook not implemented for {self.name}")

    async def process_return(self, request_data: dict) -> dict:
        """
        Handle return from redirect-based payment flow.
        Override in payment integration modules.
        """
        return {"status": "pending"}

    async def refund_transaction(self, transaction, amount: float = None) -> dict:
        """
        Process refund for a transaction.
        Override in payment integration modules.
        """
        raise NotImplementedError(f"refund_transaction not implemented for {self.name}")

    async def get_client_config(self) -> dict:
        """
        Get client-side configuration for embedded JS providers.
        Override in payment integration modules.
        """
        return {}

    # --- Card-present terminal (in-person capture) ---
    # Provider-agnostic, cloud-routed: the server sends the amount to an
    # internet-connected smart reader, which does EMV/contactless and reports back
    # — no IoT box. Override in providers that support it (e.g. Stripe Terminal).
    # Lives here (not in POS) because card-present capture is a payment concept, not
    # a POS-only one: any flow with a PaymentTransaction (e.g. collecting on an
    # invoice) can use it without the pos module installed.

    async def supports_terminal(self) -> bool:
        """Whether this provider can collect card-present payments on a physical reader.
        Override and return True in providers that implement `terminal_collect`. POS uses
        this to auto-create a Card tender when the integration is enabled."""
        return False

    async def terminal_collect(self, transaction, reader_reference, amount, tip=0.0) -> dict:
        """Drive a card-present capture on `reader_reference` for `amount` (+`tip`).
        Synchronous: returns once the reader settles or fails.

        Returns:
            {"status": "captured"|"failed",
             "gateway_reference": str|None,
             "payment_method_details": {"brand": str, "last4": str}|None,
             "error_message": str|None}
        """
        raise NotImplementedError(f"Card-present terminal capture is not supported by {self.name}.")

    async def terminal_cancel(self, reader_reference, transaction=None) -> dict:
        """Cancel the in-progress collection (operator abort). Providers cancel either
        by reader (Stripe cancels the reader's action) or by the in-flight transaction
        (Square cancels the checkout), so both are passed."""
        raise NotImplementedError(f"Terminal cancel is not supported by {self.name}.")

    async def terminal_refund(self, transaction, amount: float = None) -> dict:
        """Refund a captured terminal payment. Defaults to the provider's online
        refund; a provider may override for an on-reader (card-present) refund."""
        return await self.refund_transaction(transaction, amount)

    async def terminal_list_readers(self) -> list:
        """List the provider's registered readers for the config UI. Base returns
        none; a provider returns [{"id", "label", "status"}]."""
        return []

    # --- Tokenization (saved methods / off-session charging) ---

    async def supports_tokenization(self) -> bool:
        """Whether this gateway can save a payment method for later off-session
        charges. Override and return True in gateways that implement the hooks
        below."""
        return False

    async def save_token_from_transaction(self, transaction) -> dict:
        """After a successful payment, persist the payment method at the gateway
        for reuse and return its details.

        Override in tokenizing gateways. Return {} to indicate nothing was saved.

        Returns:
            {} or {"token_reference": str, "payment_method_type": str,
                   "payment_method_details": dict}
        """
        return {}

    async def charge_saved_token(self, transaction, token, amount: float) -> dict:
        """Charge a previously-saved token off-session (no customer interaction).
        Override in tokenizing gateways.

        Returns:
            {"status": "captured"/"failed", "gateway_reference": str,
             "error_message": str|None}
        """
        raise NotImplementedError(f"Off-session charging is not supported by {self.name}.")

    async def get_payment_integrations(cls, company_id: int = None, enabled_only: bool = True):
        """
        Get all payment integrations.

        Args:
            company_id: Optional company filter (not used currently as integrations are global)
            enabled_only: Only return enabled integrations

        Returns:
            List of Integration records that are payment providers
        """
        env = env_ctx.get()
        Integration = get_model("Integration")

        # Query integrations with integration_category = "Online Payment"
        query = Integration.filter(integration_category="Online Payment")

        if enabled_only:
            # Filter by 'enabled' field (stored) instead of 'state' (calculated)
            query = query.filter(enabled=True)

        integrations = await query.order_by("id ASC").all()

        # Sort by payment_sequence
        integrations.sort(key=lambda x: x.payment_sequence or 10)

        return integrations
