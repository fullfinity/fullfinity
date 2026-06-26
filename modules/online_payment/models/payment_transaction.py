from fullfinity.engine.base import *
from datetime import datetime
import secrets
import logging


logger = logging.getLogger(__name__)


def generate_transaction_reference():
    """Generate a unique transaction reference."""
    return f"TXN-{secrets.token_hex(4).upper()}"


class PaymentTransaction(Model):
    """
    Tracks online payment attempts and their lifecycle.
    Each transaction represents a single payment attempt through an integration.
    """

    _verbose_name = "Payment Transaction"
    _name_field = "reference"
    _track = True

    reference = Char(
        max_length=50,
        required=True,
        description="Transaction Reference",
        default=generate_transaction_reference,
        clone=False,
    )
    integration = ManyToOne(
        "Integration",
        related_name="payment_transactions",
        required=True,
        description="Payment Integration",
        on_delete="RESTRICT",
    )
    state = Selection(
        choices=["Draft", "Pending", "Authorized", "Captured", "Failed", "Cancelled", "Refunded"],
        default="Draft",
        required=True,
        description="Status",
        clone=False,
    )

    # Document references (one of these should be set)
    financial_document = ManyToOne(
        "FinancialDocument",
        related_name="online_transactions",
        description="Invoice/Bill",
        on_delete="SET NULL",
    )
    payment_link = ManyToOne(
        "PaymentLink",
        related_name="transactions",
        description="Payment Link",
        on_delete="SET NULL",
    )
    # Generic document reference for extensibility (SaleOrder, etc.)
    document_model = Char(
        max_length=100,
        description="Document Model",
        hint="Model name of the source document (e.g., SaleOrder)",
    )
    document_id = Integer(
        description="Document ID",
        hint="ID of the source document",
    )

    # Payment record (created on successful capture)
    payment = ManyToOne(
        "Payment",
        related_name="online_transactions",
        description="Payment Record",
        on_delete="SET NULL",
        clone=False,
    )

    # Amount and currency
    amount = Monetary(
        required=True,
        description="Amount",
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="payment_transactions",
        description="Currency",
        on_delete="RESTRICT",
    )
    fees = Monetary(
        description="Transaction Fees",
        currency_field="currency",
        default=0.0,
    )

    # Gateway information
    gateway_reference = Char(
        max_length=255,
        description="Gateway Reference",
        hint="Payment ID/reference from the payment gateway",
        clone=False,
    )
    gateway_status = Char(
        max_length=100,
        description="Gateway Status",
        hint="Raw status from the payment gateway",
    )

    # Contact and company
    contact = ManyToOne(
        "Contact",
        related_name="payment_transactions",
        description="Customer",
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="payment_transactions",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )

    # Timestamps
    initiated_at = Datetime(
        description="Initiated At",
        clone=False,
    )
    completed_at = Datetime(
        description="Completed At",
        clone=False,
    )

    # Error tracking
    error_message = Text(
        description="Error Message",
        hint="Error message if payment failed",
    )

    # Webhook/response logging
    webhook_log = JSON(
        description="Webhook Log",
        hint="Raw webhook payloads received for this transaction",
    )

    # Payment method details
    payment_method_type = Char(
        max_length=50,
        description="Payment Method Type",
        hint="Type of payment method used (card, bank_transfer, wallet, etc.)",
    )
    payment_method_details = JSON(
        description="Payment Method Details",
        hint="Additional details about the payment method (last 4 digits, bank name, etc.)",
    )

    # Tokenization (saved methods / off-session charging)
    payment_token = ManyToOne(
        "PaymentToken",
        related_name="transactions",
        on_delete="SET NULL",
        description="Saved Payment Token",
    )
    is_off_session = Boolean(
        default=False,
        description="Off-session",
        hint="Charged using a saved token without customer interaction",
    )
    save_payment_method = Boolean(
        default=False,
        description="Save Method",
        hint="Save the payment method for future off-session charges",
    )

    # Return URL tracking
    return_url = Char(
        max_length=500,
        description="Return URL",
        hint="URL to redirect after payment completion",
    )
    cancel_url = Char(
        max_length=500,
        description="Cancel URL",
        hint="URL to redirect if payment is cancelled",
    )
    return_path = Char(
        max_length=500,
        description="App Return Path",
        hint="App path to redirect user back to after payment (e.g., /app/invoicing_menu/...)",
    )

    # Pending action data (for deferred actions like order confirmation after payment)
    pending_action_data = JSON(
        description="Pending Action Data",
        hint="Data needed for post-payment actions (e.g., signature data for order confirmation)",
    )

    async def get_display_name(self):
        """Display name showing reference and amount."""
        currency_code = ""
        if self.currency:
            await self.fetch_related("currency")
            currency_code = self.currency.name if self.currency else ""
        self.display_name = f"{self.reference} - {currency_code} {self.amount or 0:.2f}"

    async def initiate_payment(self, return_url: str = None, cancel_url: str = None) -> dict:
        """
        Start the payment flow with the gateway.

        Args:
            return_url: URL to redirect after successful payment
            cancel_url: URL to redirect if payment is cancelled

        Returns:
            Dict with integration instructions from the provider
        """
        if self.state != "Draft":
            raise UserError("Can only initiate payment for draft transactions.")

        await self.fetch_related("integration")
        if not self.integration:
            raise UserError("No payment integration assigned to this transaction.")

        if not await self.integration.is_payment_enabled():
            raise UserError("Payment integration is not enabled.")

        # Store return URLs
        self.return_url = return_url
        self.cancel_url = cancel_url
        self.initiated_at = datetime.now()
        self.state = "Pending"
        await self.save()

        # Get payment session from integration
        try:
            integration_type = self.integration.payment_integration_type or "Redirect"
            result = await self.integration.create_payment_session(self, integration_type)
            result["transaction_id"] = self.id
            result["reference"] = self.reference
            result["integration_type"] = integration_type
            return result
        except Exception as e:
            self.state = "Failed"
            self.error_message = str(e)
            await self.save()
            raise

    async def process_gateway_response(
        self,
        status: str,
        gateway_reference: str = None,
        gateway_status: str = None,
        error_message: str = None,
        payment_method_type: str = None,
        payment_method_details: dict = None,
        raw_response: dict = None,
    ):
        """
        Process a response from the payment gateway (webhook or return).
        """
        # Map status to our state
        status_map = {
            "pending": "Pending",
            "authorized": "Authorized",
            "captured": "Captured",
            "failed": "Failed",
            "cancelled": "Cancelled",
            "refunded": "Refunded",
        }
        new_state = status_map.get(status.lower(), self.state)

        # Update transaction
        if gateway_reference:
            self.gateway_reference = gateway_reference
        if gateway_status:
            self.gateway_status = gateway_status
        if error_message:
            self.error_message = error_message
        if payment_method_type:
            self.payment_method_type = payment_method_type
        if payment_method_details:
            self.payment_method_details = payment_method_details

        # Log webhook data
        if raw_response:
            existing_log = self.webhook_log or []
            existing_log.append(
                {
                    "timestamp": datetime.now().isoformat(),
                    "data": raw_response,
                }
            )
            self.webhook_log = existing_log

        # State transition
        old_state = self.state
        self.state = new_state

        # Mark completion time for terminal states
        if new_state in ("Captured", "Failed", "Cancelled", "Refunded"):
            self.completed_at = datetime.now()

        await self.save()

        # On successful capture
        if new_state == "Captured" and old_state != "Captured":
            # Create Payment record for financial documents
            await self._create_payment_record()
            # Handle document-specific success actions (e.g., SaleOrder confirmation)
            await self._on_payment_success()

        # Update payment link if applicable
        if self.payment_link and new_state == "Captured":
            await self.fetch_related("payment_link")
            await self.payment_link.mark_used()

    async def _create_payment_record(self):
        """Create a Payment record for a successfully captured transaction."""
        env = env_ctx.get()

        # Idempotency: if this transaction has already produced a Payment, never
        # create a second one. Gateways routinely deliver the same capture via
        # more than one webhook (e.g. Stripe sends both checkout.session.completed
        # and payment_intent.succeeded) and may retry. The state guard in
        # process_gateway_response covers the sequential case; this is the durable
        # backstop keyed on the actual Payment link.
        if self.payment:
            return

        await self.fetch_related(
            "financial_document",
            "financial_document__contact",
            "financial_document__company",
            "integration",
            "currency",
            "contact",
            "company",
        )

        # Determine contact and company from document or transaction
        contact = None
        company = self.company

        if self.financial_document:
            contact = self.financial_document.contact
            company = self.financial_document.company or company
        elif self.contact:
            contact = self.contact

        if not contact:
            logger.warning(f"Transaction {self.reference}: No contact for payment record")
            return

        # Prefer the provider's configured journal; otherwise fall back to the
        # company's first Bank/Cash journal.
        Journal = get_model("Journal")
        payment_journal = None
        if self.integration:
            await self.integration.fetch_related("payment_journal")
            payment_journal = self.integration.payment_journal
        if not payment_journal:
            payment_journal = await Journal.filter(
                type__in=["Bank", "Cash"], company=company.id if company else None
            ).first()

        if not payment_journal:
            logger.warning(f"Transaction {self.reference}: No payment journal found")
            return

        # Determine payment type
        payment_type = "Receive"  # Default for customer payments
        if self.financial_document:
            if self.financial_document.type in ["Vendor Bill", "Credit Note"]:
                payment_type = "Send"

        # Create payment
        Payment = get_model("Payment")
        payment = await Payment.create(
            date=datetime.now().date(),
            contact=contact.id,
            journal=payment_journal.id,
            company=company.id if company else None,
            total_amount=self.amount,
            currency=self.currency.id if self.currency else None,
            type=payment_type,
            memo=f"Online payment - {self.reference}",
        )

        # Link payment to transaction
        self.payment = payment.id
        await self.save()

        # Save the payment method for reuse if the customer opted in.
        await self._save_payment_token()

        # Post the payment
        await payment.post()

        # Post the provider's transaction fee, if any: Dr fee expense, Cr bank.
        # (The payment booked the gross amount to the bank; this recognises the
        # fee as expense and reduces the bank to the net actually received.)
        fee = float(self.fees or 0)
        if fee > 0 and self.integration:
            await self.integration.fetch_related("payment_fee_account")
            fee_account = self.integration.payment_fee_account
            await payment_journal.fetch_related("default_account")
            bank_account = payment_journal.default_account
            if fee_account and bank_account:
                JournalEntry = get_model("JournalEntry")
                JournalEntryLine = get_model("JournalEntryLine")
                fee_entry = await JournalEntry.create(
                    journal=payment_journal,
                    date=datetime.now().date(),
                    currency=self.currency.id if self.currency else None,
                    company=company.id if company else None,
                    state="Draft",
                )
                fee_label = f"Payment fee - {self.reference}"
                await JournalEntryLine.create(
                    entry=fee_entry,
                    account=fee_account,
                    debit=fee,
                    credit=0.0,
                    label=fee_label,
                )
                await JournalEntryLine.create(
                    entry=fee_entry,
                    account=bank_account,
                    debit=0.0,
                    credit=fee,
                    label=fee_label,
                )
                await fee_entry.post()

        # Create JEL-level reconciliation if linked to a document
        if self.financial_document:
            await self.financial_document.fetch_related("entry", "entry__lines", "entry__lines__account")
            await payment.fetch_related("entry", "entry__lines", "entry__lines__account")

            recv_types = ("Receivable", "Payable")
            doc_recv_lines = (
                [l for l in (self.financial_document.entry.lines or []) if l.account and l.account.type in recv_types]
                if self.financial_document.entry
                else []
            )
            pay_recv_lines = (
                [l for l in (payment.entry.lines or []) if l.account and l.account.type in recv_types]
                if payment.entry
                else []
            )

            Reconciliation = get_model("Reconciliation")
            remaining = float(self.amount or 0)
            for doc_line in doc_recv_lines:
                if remaining <= 0:
                    break
                doc_residual = abs(doc_line.amount_residual or 0)
                match_amount = min(remaining, doc_residual)
                for pay_line in pay_recv_lines:
                    if match_amount <= 0:
                        break
                    pay_residual = abs(pay_line.amount_residual or 0)
                    if pay_residual <= 0:
                        continue
                    reconcile_amount = min(match_amount, pay_residual)
                    debit_line = doc_line if (doc_line.debit or 0) > (doc_line.credit or 0) else pay_line
                    credit_line = pay_line if (pay_line.credit or 0) > (pay_line.debit or 0) else doc_line
                    await Reconciliation.create(
                        debit_line=debit_line.id,
                        credit_line=credit_line.id,
                        amount=reconcile_amount,
                        currency=self.currency.id if self.currency else None,
                        date=datetime.now().date(),
                    )
                    match_amount -= reconcile_amount
                    remaining -= reconcile_amount

            with elevate():
                await self.financial_document.compute_totals()
                await self.financial_document.compute_payment_status()
                await self.financial_document.save()

    async def _save_payment_token(self):
        """Persist the gateway payment method as a reusable PaymentToken, if the
        customer opted to save it and the gateway supports tokenization.

        Idempotent and best-effort: never blocks the payment on a token failure.
        """
        await self.fetch_related("integration", "contact", "payment_token")
        if self.payment_token or not self.integration or not self.contact:
            return
        if not self.save_payment_method:
            return
        if not await self.integration.supports_tokenization():
            return

        try:
            data = await self.integration.save_token_from_transaction(self)
        except Exception:
            logger.exception("Transaction %s: failed to save payment token", self.reference)
            return

        ref = (data or {}).get("token_reference")
        if not ref:
            return

        PaymentToken = get_model("PaymentToken")
        token = await PaymentToken.filter(integration=self.integration.id, token_reference=ref).first()
        if not token:
            company = self.company
            if not company and self.financial_document:
                await self.fetch_related("financial_document")
                company = self.financial_document.company
            has_default = await PaymentToken.filter(
                integration=self.integration.id, contact=self.contact.id, is_default=True
            ).exists()
            token = await PaymentToken.create(
                token_reference=ref,
                integration=self.integration.id,
                contact=self.contact.id,
                company=company.id if company else None,
                payment_method_type=data.get("payment_method_type"),
                payment_method_details=data.get("payment_method_details"),
                is_default=not has_default,
            )
        self.payment_token = token.id
        await self.save()

    async def _on_payment_success(self):
        """
        Handle document-specific actions after successful payment.
        Called when transaction state changes to Captured.
        """
        # Handle SaleOrder confirmation with signature
        if self.document_model == "SaleOrder" and self.document_id:
            await self._confirm_sale_order()

    async def _confirm_sale_order(self):
        """
        Confirm a SaleOrder after successful payment.
        Applies pending signature data and confirms the order.
        """
        env = env_ctx.get()

        try:
            SaleOrder = get_model("SaleOrder")
        except Exception:
            logger.warning(f"Transaction {self.reference}: SaleOrder model not available")
            return

        order = await SaleOrder.filter(id=self.document_id).first()
        if not order:
            logger.warning(f"Transaction {self.reference}: SaleOrder {self.document_id} not found")
            return

        # Only confirm if still in Quote state
        if order.state != "Quote":
            logger.info(f"Transaction {self.reference}: SaleOrder {self.document_id} already in state {order.state}")
            return

        # Apply pending signature data if available
        pending_data = self.pending_action_data or {}
        signature_data = pending_data.get("signature_data", {})

        if signature_data:
            order.signature = signature_data.get("signature")
            order.signed_by = signature_data.get("signed_by")
            order.signed_on = datetime.now() if signature_data.get("signature") else None
            await order.save()

        # Confirm the order
        try:
            await order.action_confirm()
            logger.info(f"Transaction {self.reference}: SaleOrder {self.document_id} confirmed after payment")
        except Exception as e:
            logger.error(f"Transaction {self.reference}: Failed to confirm SaleOrder {self.document_id}: {e}")

    async def action_cancel(self):
        """Cancel a pending transaction."""
        if self.state not in ("Draft", "Pending"):
            raise UserError("Can only cancel draft or pending transactions.")

        self.state = "Cancelled"
        self.completed_at = datetime.now()
        await self.save()

    async def action_refund(self, amount: float = None):
        """Initiate a refund for this transaction."""
        if self.state != "Captured":
            raise UserError("Can only refund captured transactions.")

        await self.fetch_related("integration")

        refund_amount = amount or self.amount
        if refund_amount > self.amount:
            raise UserError("Refund amount cannot exceed transaction amount.")

        # Process refund with integration
        result = await self.integration.refund_transaction(self, refund_amount)

        if result.get("success"):
            self.state = "Refunded"
            self.completed_at = datetime.now()

            # Log refund details
            existing_log = self.webhook_log or []
            existing_log.append(
                {
                    "timestamp": datetime.now().isoformat(),
                    "type": "refund",
                    "amount": refund_amount,
                    "reference": result.get("refund_reference"),
                }
            )
            self.webhook_log = existing_log
            await self.save()

            # Reverse the financial effect so the document is no longer marked
            # paid. A full refund cancels the linked Payment, which undoes its
            # reconciliation and reverts the document's payment status. A partial
            # refund would need a partial reversing payment (not yet implemented);
            # cancelling the whole Payment there would wrongly unpay the entire
            # document, so we log it instead of over-reversing.
            if self.payment:
                await self.fetch_related("payment")
                if refund_amount >= (self.amount or 0):
                    if self.payment.state != "Cancelled":
                        await self.payment.cancel()
                else:
                    logger.warning(
                        f"Transaction {self.reference}: partial refund of "
                        f"{refund_amount} processed at the gateway, but document "
                        f"reconciliation was not adjusted (partial-refund reversal "
                        f"not yet implemented)."
                    )

            return {"success": True, "message": "Refund processed successfully."}
        else:
            raise UserError(result.get("error_message", "Refund failed."))

    async def find_by_gateway_reference(cls, gateway_reference: str, integration_id: int = None):
        """Find a transaction by its gateway reference."""
        query = cls.filter(gateway_reference=gateway_reference)
        if integration_id:
            query = query.filter(integration=integration_id)
        return await query.first()
