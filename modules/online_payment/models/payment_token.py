# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import money_is_zero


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
        of an attempt that left no record, new after one that did. None without a document.

        Unique to THIS document, not only to its id: a provider keeps keys for a day across
        everything charged through the account, and two databases of the same name (two installs
        on one test account, every throwaway hub the cloud journey makes) number their documents
        from 1 alike. A key the provider had seen with other details was refused outright, and the
        refusal read as a decline. The document's creation time, to the microsecond, tells them
        apart and never changes for this document."""
        if financial_document is None:
            return None
        from fullfinity.engine.base import elevate, epoch_seconds

        with elevate():
            document = await get_model("FinancialDocument").filter(
                id=financial_document.id).with_fields("created_date").first()
            recorded = await get_model("PaymentTransaction").filter(
                financial_document=financial_document.id).count()
        made = document.created_date if document else None
        stamp = f"{epoch_seconds(made)}{made.microsecond:06d}" if made else "0"
        return (f"{env_ctx.get().db_name}-doc{financial_document.id}-{stamp}"
                f"-charge{recorded + 1}")

    async def charge(self, amount, financial_document=None, currency=None):
        """Charge this saved method off-session — the recurring-billing primitive.

        Creates a PaymentTransaction, asks the gateway to charge the saved token
        without customer interaction, applies the result, and returns the
        transaction: Captured or Settling (paid), Failed (declined), or Pending — the
        provider never answered, so whether money moved is not known yet.

        A charge for a document carries an idempotency key built from the document and how many
        charges of it are already recorded (`_charge_idempotency_key`). A charge whose work was
        rolled back after the provider took the money — the job charging it died before it
        committed — left no record, so when it runs again it sends the same key and the provider
        replays its first answer instead of charging twice. A deliberate retry after a recorded
        decline counts that decline and gets a new key.

        An attempt with no answer (a timeout, a provider error) is NOT a decline: it stays
        Pending, and the next charge of the document sends that same attempt again, under its
        own key, so the provider answers for the first try rather than taking the money twice.
        The reconciliation sweep asks the provider about it meanwhile.

        Charging one document is serialised: the document's row is held until the work
        commits, so a customer paying with a new card and the scheduled retry take turns, and
        the second finds it paid. A document already paid is not charged again — the charge
        that paid it is returned.

        The charge runs for the company the document belongs to (else the method's): gateway
        credentials are per company, and the jobs that charge run with no company selected, so
        a plain read would use another company's account, or none.
        """
        from datetime import datetime, timezone
        from fullfinity.engine.base import elevate

        await self.fetch_related("integration", "contact", "company")
        if self.state != "Active":
            raise UserError(t("This saved payment method is {state}.", state=self.state.lower()))
        if self.verification_status != "Verified":
            raise UserError(t("This bank account has not completed verification yet."))
        if amount is None or amount <= 0:
            raise UserError(t("A charge must be for more than nothing."))

        PaymentTransaction = get_model("PaymentTransaction")
        company_id = self.company_id
        txn = None
        if financial_document is not None:
            FinancialDocument = get_model("FinancialDocument")
            with elevate():
                document = await FinancialDocument.filter(
                    id=financial_document.id).select_for_update().bypass_cache().prefetch_related(
                    "currency").first()
            if document is None:
                raise MissingError(t("The document to charge no longer exists."))
            company_id = document.company_id or company_id
            with elevate():
                if document.total_due <= 0 or money_is_zero(document.total_due, document.currency):
                    paid_by = await PaymentTransaction.filter(
                        financial_document=document.id,
                        state__in=["Settling", "Captured", "Partially Refunded", "Refunded"],
                    ).order_by("id DESC").first()
                    if paid_by:
                        return paid_by
                    raise UserError(t("{document} is already paid.",
                                      document=document.number or document.reference or document.id))
                # Paid in part since the caller looked: charge only what is still owed.
                amount = min(float(amount), float(document.total_due))
                # An earlier attempt the provider never answered goes again, as itself.
                txn = await PaymentTransaction.filter(
                    financial_document=document.id, payment_token=self.id,
                    is_off_session=True, state="Pending",
                ).order_by("id DESC").first()
            if txn is not None:
                amount = float(txn.amount)

        is_ach = self.is_ach()
        if txn is None:
            idempotency_key = await self._charge_idempotency_key(financial_document)
            txn = (await PaymentTransaction.create(
                idempotency_key=idempotency_key,
                integration=self.integration.id,
                payment_token=self.id,
                is_off_session=True,
                is_ach=is_ach,
                payment_method_type="ach" if is_ach else None,
                contact=self.contact.id,
                company=company_id,
                amount=amount,
                currency=currency.id if currency else None,
                financial_document=financial_document.id if financial_document else None,
                state="Pending",
            ))[0]

        # Only the live database charges: a copy never hits the real payment gateway. Return a
        # synthetic success so a copy's billing flow still completes, without moving
        # real money.
        from fullfinity.engine.environment import is_live

        # ACH debits are submitted (→ Settling) and settle asynchronously; cards
        # capture synchronously (→ Captured). Both flow through the same webhook
        # lifecycle afterwards (settlement / return / decline).
        with as_company(company_id):
            integration = await txn._scoped_integration()
            if not await is_live():
                result = {"status": "settling" if is_ach else "captured",
                          "gateway_reference": "NOT-LIVE", "error_message": None, "fee": 0}
            else:
                try:
                    if is_ach:
                        result = await integration.charge_ach(txn, self, amount)
                    else:
                        result = await integration.charge_saved_token(txn, self, amount)
                except Exception as exc:
                    # A gateway that RAISES did not get an answer it could map — it refused our
                    # own setup (a ConfigurationError: credentials, account), or it cannot charge
                    # this way at all. Nothing it reports as possibly charged lands here: an
                    # unanswered request is returned as "pending", never raised. So the attempt
                    # is recorded as failed, with the reason, and the error goes to the caller
                    # (which tells staff about a ConfigurationError instead of dunning).
                    await txn.process_gateway_response(
                        status="failed", error_message=str(exc) or t("The payment provider gave no reason."))
                    raise
        await txn.process_gateway_response(
            status=result.get("status"),
            gateway_reference=result.get("gateway_reference"),
            error_message=result.get("error_message"),
            fees=result.get("fee"),
            fee_currency=result.get("fee_currency"),
        )
        if result.get("status") in ("captured", "settling"):
            self.last_used = datetime.now(timezone.utc)
            await self.save()
        return txn
