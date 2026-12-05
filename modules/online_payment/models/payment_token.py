# SPDX-License-Identifier: Apache-2.0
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
    # `state` is the credential's standing at the gateway (revoked with the Revoke button,
    # expired by the gateway) — not a document workflow, and nothing on a revoked method is
    # worth protecting from the admin who may want to delete it. Nothing locks.
    _controlled_edits = []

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
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )
    company = ManyToOne(
        "Company",
        related_name="payment_tokens",
        on_delete="CASCADE",
        description="Company",
    )

    payment_method_type = Char(max_length=50, description="Method Type", hint="card, ach, ...")
    # Display-only metadata. Card: {brand, last4, exp_month, exp_year}. ACH:
    # {bank_name, last4, account_type}. No raw PAN / full account number.
    payment_method_details = JSON(description="Method Details")

    state = Selection(
        choices=["Active", "Revoked", "Expired"],
        default="Active",
        max_length=20,
        description="Status",
    )
    is_default = Boolean(default=False, description="Default Method")
    last_used = Datetime(description="Last Used")

    # --- ACH bank mandate ---
    # A bank debit needs a stored authorization (NACHA mandate) distinct from the
    # payment-method handle, and (for the micro-deposit path) a verification step
    # before it can be charged.
    mandate_reference = Char(
        max_length=255,
        description="Mandate Reference",
        hint="Gateway's stored bank-debit authorization id, when separate from the "
        "payment-method handle.",
    )
    verification_status = Selection(
        choices=["Verified", "Pending Verification", "Failed"],
        default="Verified",
        max_length=30,
        description="Verification",
        hint="Bank-debit mandates verified by micro-deposits start Pending until the "
        "customer confirms the amounts; instant-verified and card methods are Verified.",
    )

    _unique_together = [("integration", "token_reference")]

    @Model.method
    async def action_revoke(cls, records):
        """Stop using this saved method. It stays on record (past payments name it) but is
        never offered or charged again."""
        for token in records:
            if token.state != "Active":
                raise UserError(t("Only an active payment method can be revoked."))
        await cls.update(records, state="Revoked")

    def is_ach(self) -> bool:
        """Whether this saved method is a bank debit (ACH) rather than a card/wallet."""
        return (self.payment_method_type or "").lower() in ("ach", "bank_transfer", "bank_debit")

    @Model.calculate("payment_method_type", "payment_method_details")
    async def compute_display_name(self):
        for record in self:
            details = record.payment_method_details or {}
            last4 = details.get("last4")
            if record.is_ach():
                bank = details.get("bank_name") or "Bank"
                record.display_name = f"{bank} •••• {last4}" if last4 else bank
                continue
            brand = details.get("brand") or record.payment_method_type or "Card"
            record.display_name = (
                f"{brand.title()} •••• {last4}" if last4 else (brand.title() if brand else "Saved Method")
            )

    async def _charge_idempotency_key(self, financial_document):
        """The provider key for the next charge of `financial_document`: stable across a repeat
        of an attempt that left no record, new after one that did. None without a document."""
        if financial_document is None:
            return None
        from fullfinity.engine.base import elevate

        with elevate():
            recorded = await get_model("PaymentTransaction").filter(
                financial_document=financial_document.id).count()
        return f"{env_ctx.get().db_name}-doc{financial_document.id}-charge{recorded + 1}"

    async def charge(self, amount, financial_document=None, currency=None):
        """Charge this saved method off-session — the recurring-billing primitive.

        Creates a PaymentTransaction, asks the gateway to charge the saved token
        without customer interaction, applies the result, and returns the
        transaction (state Captured/Failed).

        A charge for a document carries an idempotency key built from the document and how many
        charges of it are already recorded (`_charge_idempotency_key`). A charge whose work was
        rolled back after the provider took the money — the job charging it died before it
        committed — left no record, so when it runs again it sends the same key and the provider
        replays its first answer instead of charging twice. A deliberate retry after a recorded
        decline counts that decline and gets a new key.
        """
        from datetime import datetime, timezone

        await self.fetch_related("integration", "contact", "company")
        if self.state != "Active":
            raise UserError(t("This saved payment method is {state}.", state=self.state.lower()))
        if self.verification_status != "Verified":
            raise UserError(t("This bank account has not completed verification yet."))
        if amount is None or amount <= 0:
            raise UserError("Charge amount must be positive.")

        is_ach = self.is_ach()
        PaymentTransaction = get_model("PaymentTransaction")
        idempotency_key = await self._charge_idempotency_key(financial_document)
        txn = await PaymentTransaction.create(
            idempotency_key=idempotency_key,
            integration=self.integration.id,
            payment_token=self.id,
            is_off_session=True,
            is_ach=is_ach,
            payment_method_type="ach" if is_ach else None,
            contact=self.contact.id,
            company=self.company.id if self.company else None,
            amount=amount,
            currency=currency.id if currency else None,
            financial_document=financial_document.id if financial_document else None,
            state="Pending",
        )

        # Only the live database charges: a copy never hits the real payment gateway. Return a
        # synthetic success so a copy's billing flow still completes, without moving
        # real money.
        from fullfinity.engine.environment import is_live

        # ACH debits are submitted (→ Settling) and settle asynchronously; cards
        # capture synchronously (→ Captured). Both flow through the same webhook
        # lifecycle afterwards (settlement / return / decline).
        if not await is_live():
            result = {"status": "settling" if is_ach else "captured",
                      "gateway_reference": "NOT-LIVE", "error_message": None, "fee": 0}
        elif is_ach:
            result = await self.integration.charge_ach(txn, self, amount)
        else:
            result = await self.integration.charge_saved_token(txn, self, amount)
        await txn.process_gateway_response(
            status=result.get("status"),
            gateway_reference=result.get("gateway_reference"),
            error_message=result.get("error_message"),
            fees=result.get("fee"),
        )
        if result.get("status") in ("captured", "settling"):
            self.last_used = datetime.now(timezone.utc)
            await self.save()
        return txn
