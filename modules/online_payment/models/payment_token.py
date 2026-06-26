from fullfinity.engine.base import *


class PaymentToken(Model):
    """A reusable payment method saved at a gateway (e.g. a Stripe payment method
    attached to a customer), enabling off-session / recurring charges without the
    customer re-entering card details.

    The token_reference is the gateway's handle (e.g. Stripe `pm_...`); no raw
    card data is ever stored here — only display metadata (brand / last4 / expiry).
    """

    _verbose_name = "Payment Token"
    _name_field = "display_name"

    display_name = Char(
        max_length=100,
        calculate="compute_display_name",
        store=True,
        description="Saved Method",
    )
    token_reference = Char(
        max_length=255,
        required=True,
        index=True,
        description="Gateway Token",
        hint="The gateway's reusable payment-method handle (e.g. Stripe pm_...)",
    )
    integration = ManyToOne(
        "Integration",
        related_name="payment_tokens",
        required=True,
        on_delete="CASCADE",
        description="Gateway",
    )
    contact = ManyToOne(
        "Contact",
        related_name="payment_tokens",
        required=True,
        on_delete="CASCADE",
        description="Customer",
    )
    company = ManyToOne(
        "Company",
        related_name="payment_tokens",
        on_delete="CASCADE",
        description="Company",
    )

    payment_method_type = Char(max_length=50, description="Method Type", hint="card, bank_transfer, ...")
    # Display-only metadata: {brand, last4, exp_month, exp_year}. No raw PAN.
    payment_method_details = JSON(description="Method Details")

    state = Selection(
        choices=["Active", "Revoked", "Expired"],
        default="Active",
        max_length=20,
        description="Status",
    )
    is_default = Boolean(default=False, description="Default Method")
    last_used = Datetime(description="Last Used")

    _unique_together = [("integration", "token_reference")]

    @Model.calculate("payment_method_type", "payment_method_details")
    async def compute_display_name(self):
        for record in self:
            details = record.payment_method_details or {}
            brand = details.get("brand") or record.payment_method_type or "Card"
            last4 = details.get("last4")
            record.display_name = (
                f"{brand.title()} •••• {last4}" if last4 else (brand.title() if brand else "Saved Method")
            )

    async def charge(self, amount, financial_document=None, currency=None):
        """Charge this saved method off-session — the recurring-billing primitive.

        Creates a PaymentTransaction, asks the gateway to charge the saved token
        without customer interaction, applies the result, and returns the
        transaction (state Captured/Failed).
        """
        from datetime import datetime, timezone

        await self.fetch_related("integration", "contact", "company")
        if self.state != "Active":
            raise UserError(f"This saved payment method is {self.state.lower()}.")
        if amount is None or amount <= 0:
            raise UserError("Charge amount must be positive.")

        PaymentTransaction = get_model("PaymentTransaction")
        txn = await PaymentTransaction.create(
            integration=self.integration.id,
            payment_token=self.id,
            is_off_session=True,
            contact=self.contact.id,
            company=self.company.id if self.company else None,
            amount=amount,
            currency=currency.id if currency else None,
            financial_document=financial_document.id if financial_document else None,
            state="Pending",
        )

        result = await self.integration.charge_saved_token(txn, self, amount)
        await txn.process_gateway_response(
            status=result.get("status"),
            gateway_reference=result.get("gateway_reference"),
            error_message=result.get("error_message"),
        )
        if result.get("status") == "captured":
            self.last_used = datetime.now(timezone.utc)
            await self.save()
        return txn
