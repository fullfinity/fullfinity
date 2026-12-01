# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.modules.invoicing.models._ach import MANDATE_REVOKING_CODES
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.utils import compare, money_is_zero, round_float, round_money
from datetime import datetime
from urllib.parse import urlencode, urlsplit
import hmac
import secrets
import logging


logger = logging.getLogger(__name__)


def generate_transaction_reference():
    """Generate a unique transaction reference."""
    return f"TXN-{secrets.token_hex(4).upper()}"


def generate_checkout_token():
    """Generate the secret that authorises this attempt's checkout page."""
    return secrets.token_urlsafe(32)


# From a state in which the money is recorded, the only states an event may move it to.
# A transaction in any other state takes whatever the gateway reports.
_FORWARD_FROM = {
    "Settling": frozenset({"Settling", "Captured", "Failed", "Returned", "Refunded"}),
    "Captured": frozenset({"Captured", "Refunded", "Returned"}),
    "Refunded": frozenset({"Refunded"}),
    "Returned": frozenset({"Returned"}),
}


class PaymentTransaction(Model):
    """
    Tracks online payment attempts and their lifecycle.
    Each transaction represents a single payment attempt through an integration.
    """

    _verbose_name = "Payment Transaction"
    _name_field = "reference"
    _track = True
    # Once the gateway has answered, the attempt's TERMS are history: what was asked for
    # (amount, currency, surcharge), from whom, for which document, through which gateway.
    # Its OUTCOME keeps moving, from gateways, webhooks, the reconciliation sweep and the
    # Refund button, not all of them elevated: a late capture of a Failed attempt, a refund
    # or bank return of a Captured one, the Payment it books, the token it saves, every
    # field `process_gateway_response` stamps. Those are the exclusions.
    _controlled_edits = [{
        "id": "transaction_answered",
        "condition": "Q(state__in=['Authorized', 'Settling', 'Captured', 'Failed', 'Cancelled', "
        "'Refunded', 'Returned'])",
        "exclusions": [
            "state", "gateway_reference", "gateway_status", "error_message", "webhook_log",
            "fees", "completed_at", "settled_at", "is_ach", "return_code", "return_reason",
            "payment_method_type", "payment_method_details", "payment", "payment_token",
        ],
        "message": "This payment has already been processed by the payment provider. "
        "Start a new payment to collect a different amount.",
    }]

    reference = Char(
        max_length=50,
        required=True,
        description="Transaction Reference",
        default=generate_transaction_reference,
        clone=False,
    )
    # Set when the caller has NOT decided how this is to be paid — an ecommerce order with
    # several gateways enabled, a payment link with no gateway pinned. The checkout page
    # then offers the payer the (gateway × method) quotes before starting a session. Left
    # False when the choice was already made for them (a staff member collecting on a
    # specific gateway, a link pinned to one).
    payer_chooses_method = Boolean(
        default=False,
        description="Payer Chooses Method",
        hint="Offer the payment methods on the checkout page instead of using the one already chosen",
        clone=False,
    )
    # The checkout page is public — the payer is often anonymous, and the page carries the
    # gateway's client secret — so it is authorised by this per-attempt secret rather than
    # by the reference, which is short and appears in exported documents.
    checkout_token = Char(
        max_length=64,
        description="Checkout Token",
        hint="Secret that authorises this attempt's public checkout page",
        default=generate_checkout_token,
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
        # Settling / Returned exist for delayed-settlement rails (ACH bank debit):
        # a debit is submitted (Settling), later settles (Captured) or is returned by
        # the bank days later (Returned) — a reversal even of an already-settled payment.
        # Instant rails (cards/wallets) never touch Settling/Returned.
        choices=[
            "Draft",
            "Pending",
            "Authorized",
            "Settling",
            "Captured",
            "Failed",
            "Cancelled",
            "Refunded",
            "Returned",
        ],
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
        hint="Model name of the source record (e.g., SaleOrder)",
    )
    document_id = Integer(
        nullable=True,
        description="Document ID",
        hint="ID of the source record",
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
        # Defaults to the company's own base currency — the amounts on this record are
        # held in it, and a blank leaves every Monetary here with no currency to render
        # or convert against. A caller that means another currency simply passes one.
        default=lambda self: get_user_company_currency(self),
    )
    fees = Monetary(
        description="Transaction Fees",
        currency_field="currency",
        default=0.0,
    )
    payment_adjustment = Monetary(
        description="Surcharge / Discount",
        currency_field="currency",
        default=0.0,
        hint="The method fee-recovery included in Amount: POSITIVE = card surcharge "
        "(nets to bank charges), NEGATIVE = non-card discount (posts to sales discount). "
        "The invoice is settled at Amount minus this.",
        clone=False,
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
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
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
    settled_at = Datetime(
        description="Settled At",
        hint="When a delayed-settlement (ACH) debit actually settled at the bank",
        clone=False,
    )

    # --- ACH / delayed-settlement bank debit ---
    is_ach = Boolean(
        default=False,
        description="ACH Bank Debit",
        hint="A delayed-settlement bank debit: recorded on submission against the "
        "in-transit account, confirmed on settlement, reversible on a bank return.",
        clone=False,
    )
    return_code = Char(
        max_length=10,
        description="Return Code",
        hint="Bank return/reason code when an ACH debit is returned (e.g. R01 NSF, "
        "R02 account closed, R10 unauthorized).",
        clone=False,
    )
    return_reason = Char(
        max_length=255,
        description="Return Reason",
        hint="Human-readable reason the debit was returned by the bank.",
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

    # ---------------------------------------------------------------------------------
    # Where the payer is sent back to
    # ---------------------------------------------------------------------------------
    #
    # `return_path` arrives from the browser (the portal modal, a payment link, the ACH
    # flow) and every route that finishes a payment redirects to it. A check for a leading
    # "/" let `//evil.example/x` and `/\evil.example` through — both of which a browser
    # reads as ANOTHER HOST — so a link mailed from the merchant's own domain could land the
    # payer on a look-alike page right after paying. One validator answers the question, on
    # the way in (create/update refuse it) and on the way out (every redirect re-checks it,
    # which also covers rows stored before the check existed).

    def safe_return_path(cls, path) -> str | None:
        """`path` when it is a same-site path, else None. Never a host, scheme or `//`."""
        if not path or not isinstance(path, str):
            return None
        if not path.startswith("/") or path.startswith("//"):
            return None
        # A backslash is read as a slash by browsers (`/\host` → `//host`), and a control
        # character can split the Location header; neither belongs in an app path.
        if "\\" in path or any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
            return None
        parts = urlsplit(path)
        if parts.scheme or parts.netloc:
            return None
        return path

    def _assert_safe_return_path(cls, vals):
        path = vals.get("return_path")
        if path and cls.safe_return_path(path) is None:
            raise ValidationError(t("The return address must be a page on this site."))

    async def create(cls, records):
        for record in records:
            cls._assert_safe_return_path(record)
        return await super().create(records)

    async def update(cls, records, **vals):
        cls._assert_safe_return_path(vals)
        return await super().update(records, **vals)

    def with_checkout_token(self, url: str | None) -> str | None:
        """`url` carrying this attempt's secret, so the browser leg that comes back to us
        (return, cancel, bank-link return) can prove it belongs to this attempt. The
        reference alone is printed on payment memos and exports; it authorises nothing."""
        if not url:
            return url
        separator = "&" if "?" in url else "?"
        return f"{url}{separator}{urlencode({'checkout_token': self.checkout_token or ''})}"

    def checkout_token_matches(self, token) -> bool:
        """Constant-time check of a presented token against this attempt's own secret."""
        stored = self.checkout_token or ""
        return bool(stored and token) and hmac.compare_digest(stored.encode(), str(token).encode())

    # ---------------------------------------------------------------------------------
    # The ONE check a gateway's answer passes before it moves money in our books
    # ---------------------------------------------------------------------------------
    #
    # A browser return used to carry the gateway object to read (a Checkout session, a
    # PayPal order, a Square payment) in its query string, and nothing compared that object
    # with the attempt it was being recorded against. A genuine $1 payment's id replayed onto
    # a $5,000 attempt read back "succeeded" from the gateway and booked $5,000. Providers
    # now only EXTRACT what the gateway holds — amount, currency, our reference, the object
    # id — and this decides whether it is this attempt's money, the same way for all of them.

    _CONFIRMING_STATUSES = ("captured", "settling", "authorized")

    async def verify_gateway_result(self, result: dict, bound_reference: str = None) -> dict:
        """`result` unchanged when it may be recorded against this attempt; otherwise a copy
        whose status is ``"unverified"`` (recorded nowhere) and whose `error_message` says why.

        Only an outcome that would record funds is checked — a failure or a still-pending
        answer moves no money. A confirming result must carry:

        - ``amount`` and ``currency``: what the gateway actually holds, which must equal
          this attempt's amount (at the currency's rounding) and currency;
        - a binding to THIS attempt: ``merchant_reference`` equal to our reference, or
          ``gateway_object`` equal to `bound_reference` — the gateway id stored server-side
          when this attempt's session was created;
        - a gateway id not already bound to a different attempt.

        A provider that cannot report these has not verified anything, so its "captured" is
        not recorded from a browser return; the webhook or the reconciliation sweep, which
        read the gateway by the stored reference, record it instead.
        """
        result = dict(result or {})
        status = (result.get("status") or "").lower()
        if status not in self._CONFIRMING_STATUSES:
            return result

        problem = None
        await self.fetch_related("currency")
        amount = result.get("amount")
        currency = (result.get("currency") or "").upper()
        expected_currency = (self.currency.name if self.currency else "").upper()

        if amount is None or not currency:
            problem = "the payment provider did not report the amount it holds"
        elif currency != expected_currency:
            problem = f"currency {currency} does not match {expected_currency}"
        else:
            rounding = (self.currency.rounding if self.currency else 0) or 0.01
            if compare(float(amount), float(self.amount), rounding=rounding) != 0:
                problem = f"amount {amount} does not match {self.amount}"

        if problem is None:
            merchant_reference = result.get("merchant_reference")
            gateway_object = result.get("gateway_object")
            bound = (merchant_reference and merchant_reference == self.reference) or (
                gateway_object and bound_reference and gateway_object == bound_reference
            )
            if not bound:
                problem = "the gateway payment is not the one created for this attempt"

        if problem is None:
            ids = {
                value
                for value in (result.get("gateway_reference"), result.get("gateway_object"))
                if value
            }
            if ids:
                elsewhere = await get_model("PaymentTransaction").filter(
                    Q(gateway_reference__in=list(ids)) & Q(id__neq=self.id)
                ).exists()
                if elsewhere:
                    problem = "the gateway payment is already recorded on another attempt"

        if problem is None:
            return result

        logger.error(
            "Transaction %s: refused a %s reported on return — %s (gateway answer: %s)",
            self.reference, status, problem, result,
        )
        return {
            "status": "unverified",
            "error_message": t("The payment could not be verified with the payment provider."),
        }

    async def record_payer_abandoned(self, status: str, error_message: str = None, raw_response: dict = None) -> bool:
        """Record a cancel or failure that came through the PAYER's browser.

        Only an attempt that has not reached the gateway's confirmation can be abandoned:
        Draft or Pending. A browser leg is not evidence that money moved back, so it must
        never cancel a Captured attempt or fail a Settling debit — both of which reverse a
        posted Payment. Those outcomes arrive only from the gateway itself (webhook, API
        read by the sweep). Returns whether anything was recorded.
        """
        if self.state not in ("Draft", "Pending"):
            logger.warning(
                "Transaction %s: ignored a payer-side %s in state %s",
                self.reference, status, self.state,
            )
            return False
        await self.process_gateway_response(
            status=status, error_message=error_message, raw_response=raw_response,
        )
        return True

    async def get_display_name(self):
        """Display name showing reference and amount."""
        number_format = await ambient_number_locale()
        for record in self:
            currency_code = ""
            if record.currency:
                await record.fetch_related("currency")
                currency_code = record.currency.name if record.currency else ""
            record.display_name = f"{record.reference} - {currency_code} {format_monetary(record.amount, record.currency, show_symbol=False, locale=number_format)}"

    def checkout_url(self, base_url: str = "") -> str:
        """The public checkout page for this attempt, carrying its authorising token.

        One address serves every presentation — hosted redirect, embedded form, QR — so a
        caller that wants a payer to pay hands over this URL and knows nothing about how
        the gateway wants to be drawn.
        """
        return f"{base_url}/online_payment/checkout/{self.reference}?token={self.checkout_token or ''}"

    async def restart_attempt(self):
        """Abandon this un-confirmed attempt and return a fresh Draft one in its place.

        A gateway session belongs to a single attempt and its client secret is not ours to
        store, so a payer who reloads or backs into the checkout page cannot be handed the
        session that was already created for them. The truthful record of that is a new
        attempt and a cancelled predecessor — not a transaction that quietly starts a
        second session under the first one's reference.
        """
        if self.state not in ("Draft", "Pending"):
            raise UserError("This payment has already been completed.")

        await self.fetch_related("integration", "currency", "company", "contact")
        replacement = await get_model("PaymentTransaction").create(
            integration=self.integration_id,
            amount=self.amount,
            currency=self.currency_id,
            company=self.company_id,
            contact=self.contact_id,
            financial_document=self.financial_document_id,
            payment_link=self.payment_link_id,
            document_model=self.document_model,
            document_id=self.document_id,
            return_path=self.return_path,
            # Carry the quote: the surcharge was already folded into `amount`, so the
            # replacement must keep both halves or the payer is charged a different total.
            payment_method_type=self.payment_method_type,
            payment_adjustment=self.payment_adjustment,
            pending_action_data=self.pending_action_data,
            save_payment_method=self.save_payment_method,
        )

        if self.state == "Pending":
            await self.process_gateway_response(
                status="cancelled",
                error_message="Superseded by a new payment attempt.",
            )
        else:
            await self.update(state="Cancelled", completed_at=utc_now())

        return replacement[0]

    async def apply_method_charge(self, method_type: str):
        """Fold the chosen method's surcharge/discount into this transaction: `amount`
        becomes base + adjustment and `payment_adjustment` records it, so the gateway
        charges the surcharged total and the accounting split settles the invoice at
        face. Idempotent — recomputes the base by backing out any existing adjustment,
        so re-choosing a method re-quotes cleanly."""
        if not method_type:
            return self
        await self.fetch_related("integration", "currency")
        base = round_money(float(self.amount) - float(self.payment_adjustment), self.currency)
        sc = await self.integration.compute_surcharge(base, method_type, self.currency)
        adjustment = round_money(float(sc.get("amount") or 0), self.currency)
        self.payment_adjustment = adjustment
        self.amount = round_money(base + adjustment, self.currency)
        self.payment_method_type = method_type
        await self.save()
        return self

    async def initiate_payment(self, return_url: str = None, cancel_url: str = None, integration_type: str = None) -> dict:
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

        # Store return URLs, each carrying this attempt's secret: the gateway sends the payer's
        # browser back to them, and the return/cancel endpoints act only for a browser that
        # can show it (the reference in `txn=` is not a secret).
        self.return_url = self.with_checkout_token(return_url)
        self.cancel_url = self.with_checkout_token(cancel_url)
        self.initiated_at = utc_now()
        self.state = "Pending"
        await self.save()

        # Get payment session from integration
        try:
            # A caller may force the presentation (e.g. POS requests "QR Code" regardless
            # of the integration's web presentation); otherwise use the configured one.
            integration_type = integration_type or self.integration.payment_integration_type or "Redirect"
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
        return_code: str = None,
        return_reason: str = None,
        fees: float = None,
        dispute_fee: float = None,
    ):
        """
        Process a response from the payment gateway (webhook or return).
        """
        # Processor fee (e.g. Stripe's), when the gateway reported one. Recorded so
        # _create_payment_record books it as an expense and cash lands net of fee.
        if fees is not None:
            self.fees = fees
        # Map status to our state
        status_map = {
            "pending": "Pending",
            "authorized": "Authorized",
            # ACH: submitted to the network but funds not yet settled.
            "settling": "Settling",
            "captured": "Captured",
            "failed": "Failed",
            "cancelled": "Cancelled",
            "refunded": "Refunded",
            # ACH: the bank reversed a debit (NSF/closed/unauthorized), even one
            # that had already settled — reverses the recorded payment.
            "returned": "Returned",
        }
        new_state = status_map.get(status.lower(), self.state)

        # Gateways deliver events out of order and retry them, so a late `pending` or
        # `authorized` can arrive after the capture it preceded. Once money is recorded the
        # state only moves forward — to settlement, a refund or a bank return; anything else
        # is a stale event and changes nothing (it used to put a captured, booked payment
        # back to Pending, where the reconciliation sweep then treated it as unconfirmed).
        forward_only = _FORWARD_FROM.get(self.state)
        if forward_only is not None and new_state not in forward_only:
            new_state = self.state

        # Update transaction
        if gateway_reference:
            self.gateway_reference = gateway_reference
        if gateway_status:
            self.gateway_status = gateway_status
        if error_message:
            self.error_message = error_message
        if payment_method_type:
            self.payment_method_type = payment_method_type
            # A gateway may only reveal that a payment is a bank debit mid-flight (e.g.
            # the payer picks ACH on the hosted page). Flag it so the funds are recorded
            # in-transit — must happen before the funds-recording block below.
            if payment_method_type.lower() in ("us_bank_account", "ach", "bank_transfer", "bank_debit"):
                self.is_ach = True
        if payment_method_details:
            self.payment_method_details = payment_method_details
        if return_code:
            self.return_code = return_code
        if return_reason:
            self.return_reason = return_reason

        # Log webhook data. Copy into a NEW list — dirty tracking compares the field
        # against a shallow snapshot, so mutating the existing list in place then
        # reassigning the same reference is not detected and never persists.
        if raw_response:
            existing_log = list(self.webhook_log or [])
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
        if new_state in ("Captured", "Failed", "Cancelled", "Refunded", "Returned"):
            self.completed_at = utc_now()
        # Record when a delayed-settlement debit actually settled.
        if new_state == "Captured" and self.is_ach:
            self.settled_at = utc_now()

        await self.save()

        # Record the accounting Payment when funds are first confirmed. For instant
        # rails that is Captured; for ACH it is Settling (money is in-transit and the
        # document should read as paid, against the in-transit account — settlement
        # then clears it to Bank via reconciliation, a return reverses it). Recording
        # is idempotent (guards on self.payment), so a later Settling→Captured for the
        # same debit does not double-post.
        funds_states = ("Settling", "Captured")
        if new_state in funds_states and old_state not in funds_states:
            # Create Payment record for financial documents
            await self._create_payment_record()
            # Handle document-specific success actions (e.g., SaleOrder confirmation)
            await self._on_payment_success()

        # A bank return reverses an already-recorded ACH debit (customer still owes).
        if new_state == "Returned" and old_state != "Returned":
            await self._reverse_for_return()
        # The same invariant, reported differently: once funds have been RECORDED, any
        # terminal-bad outcome has to un-record them. A bank debit posts its Payment at
        # Settling — optimistically, because the money is in transit and the document
        # should read as paid — so a debit that then fails before settling must reverse
        # exactly as a post-settlement return does. Enforced here rather than in each
        # gateway: Stripe's webhook remembers to report an ACH failure as "returned", but
        # a provider's status lookup, another gateway, or the reconciliation sweep can all
        # legitimately report plain "failed", and every one of them would otherwise leave
        # the Payment posted and the invoice reading paid for money that never arrived.
        elif new_state in ("Failed", "Cancelled") and old_state in funds_states:
            await self._reverse_for_return()

        # A refund or card chargeback reverses the SALE — cash back + a credit note
        # reversing revenue & tax (a chargeback also expenses its dispute fee).
        if new_state == "Refunded" and old_state != "Refunded":
            await self._reverse_sale(dispute_fee=dispute_fee or 0.0)

        # Update payment link if applicable (a link is spent once funds are confirmed)
        if self.payment_link and new_state in funds_states and old_state not in funds_states:
            await self.fetch_related("payment_link")
            await self.payment_link.mark_used()

    async def _resolve_integration_accounts(self, company):
        """Resolve the integration's `company_scoped` payment_journal + payment_fee_account
        for `company`. The Integration is a shared record with per-company config, but
        payment posting runs in a webhook/return context with no active company — so a
        plain read resolves to the global default, not this company's value. Act as the
        company and re-fetch (bypass_cache re-extracts the JSONB under it).

        Returns (payment_journal, payment_fee_account) — either may be None.
        """
        if not self.integration or not company:
            # No company context to scope to: fall through to the caller's defaults.
            if self.integration and not company:
                await self.integration.fetch_related("payment_journal", "payment_fee_account")
                return self.integration.payment_journal, self.integration.payment_fee_account
            return None, None

        Integration = get_model("Integration")
        with as_company(company.id):
            integration = await Integration.filter(id=self.integration.id).bypass_cache().first()
            if not integration:
                return None, None
            await integration.fetch_related("payment_journal", "payment_fee_account")
            return integration.payment_journal, integration.payment_fee_account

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

        # The integration is a shared record; its payment_journal / payment_fee_account
        # are company_scoped, so resolve them explicitly for THIS transaction's company
        # (a webhook/return runs with no active company → a naive read would fall back to
        # the global default instead of the company's value).
        scoped_journal, scoped_fee_account = await self._resolve_integration_accounts(company)

        # Prefer the provider's configured journal; otherwise fall back to the
        # company's first Bank/Cash journal.
        Journal = get_model("Journal")
        payment_journal = scoped_journal
        if not payment_journal:
            payment_journal = await Journal.resolve_default(
                company.id if company else None, ["Bank", "Cash"]
            )

        if not payment_journal:
            logger.warning(f"Transaction {self.reference}: No payment journal found")
            return

        # Direction AND partner come from the document being paid: a debit note is a
        # vendor's refund — money received, but settled on Payable where the note sits.
        # Deriving the account from the direction alone put it on Receivable, where it
        # could never meet the note. A transaction with no document is a customer receipt.
        payment_type, partner_type = "Receive", "Customer"
        if self.financial_document:
            payment_type, partner_type = self.financial_document.settling_payment_side()

        # An online payment is confirmed by a gateway webhook / portal return whose
        # actor has NO accounting access. Recording the Payment, posting its GL entry
        # and fee, saving the token, and reconciling are all system-maintained ledger
        # writes, so run the whole posting body as a system op.
        # `amount` is what the customer paid, INCLUDING any surcharge/discount. The
        # Payment that settles the invoice is the invoice FACE (amount − adjustment); the
        # adjustment posts separately (surcharge → bank charges, discount → sales
        # discount) so the document reconciles at face and isn't over/under-paid.
        await self.fetch_related("currency")
        adjustment = round_money(float(self.payment_adjustment), self.currency)
        base_amount = round_money(float(self.amount) - adjustment, self.currency)

        with elevate():
            # Create payment
            Payment = get_model("Payment")
            payment = await Payment.create(
                date=datetime.now().date(),
                contact=contact.id,
                journal=payment_journal.id,
                company=company.id if company else None,
                total_amount=base_amount,
                currency=self.currency.id if self.currency else None,
                type=payment_type,
                partner_type=partner_type,
                # Raised FOR this document: it settles on the document's own control
                # account (see Payment.control_account).
                financial_document=self.financial_document.id if self.financial_document else None,
                memo=f"Online payment - {self.reference}",
            )

            # Link payment to transaction
            self.payment = payment.id
            await self.save()

            # Save the payment method for reuse if the customer opted in.
            await self._save_payment_token()

            # Post the payment. An ACH debit is in-transit money on submission — it
            # is NOT in the bank until it settles — so force the in-transit
            # (Outstanding) account regardless of the company's global setting;
            # bank reconciliation later clears it to Bank on settlement, and a
            # return reverses it. Instant rails follow the company setting.
            if self.is_ach:
                await payment.with_ctx(force_outstanding=True).post()
            else:
                await payment.post()

            # The fee and the surcharge/discount are amounts in the TRANSACTION's currency;
            # the ledger's debit/credit are in the company's. Book them at the payment's own
            # rate — the rate its cash leg was booked at — so they reduce that cash by what
            # it actually is, and carry the foreign amount alongside.
            await payment.fetch_related("currency", "company", "company__currency")
            company_rounding = (
                payment.company.currency.rounding
                if payment.company and payment.company.currency
                else 0.01
            )
            payment_rate = float(payment.exchange_rate or 1.0)
            transaction_currency_id = payment.currency.id if payment.currency else None

            def _company_amount(foreign):
                return round_float(foreign * payment_rate, rounding=company_rounding)

            # Post the provider's transaction fee, if any: Dr fee expense, Cr the same
            # cash account the payment debited. (The payment booked the gross amount to
            # that account; this recognises the fee as expense and reduces it to the net
            # actually received.) When the company uses the outstanding-funds flow the
            # gross sits in the Outstanding account, so the fee reduces that — leaving the
            # net for bank reconciliation to clear to Bank.
            fee = float(self.fees)
            if fee > 0 and self.integration:
                # Use the integration's configured fee account, else resolve the
                # bank_charges role (also where card surcharge recovery nets, by design).
                # required=False + a warning rather than raising: this runs in a gateway
                # webhook after the payment itself is already posted, so a rare
                # unresolvable chart must not error the webhook into a retry loop — it
                # loudly skips the fee leg instead of silently dropping it (the old bug).
                fee_account = scoped_fee_account
                if not fee_account:
                    fee_account = await get_model("Account").resolve_role(
                        "bank_charges",
                        company_id=company.id if company else None,
                        required=False,
                    )
                    if not fee_account:
                        logger.warning(
                            f"Transaction {self.reference}: no bank_charges account "
                            f"resolved; skipping {fee} fee posting. Map it in Setup → "
                            f"Key Accounts."
                        )
                await payment_journal.fetch_related("default_account")
                # ACH posted to the in-transit account above, so its fee must reduce
                # the same in-transit balance (not Bank) to stay consistent.
                use_outstanding = self.is_ach or await get_model("Configuration").use_outstanding_for(company.id if company else None)
                if use_outstanding:
                    bank_account = await payment_journal.resolve_outstanding_account(payment_type)
                else:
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
                    fee_company = _company_amount(fee)
                    await JournalEntryLine.create(
                        entry=fee_entry,
                        account=fee_account,
                        debit=fee_company,
                        credit=0.0,
                        label=fee_label,
                        currency=transaction_currency_id,
                        amount_currency=fee,
                    )
                    await JournalEntryLine.create(
                        entry=fee_entry,
                        account=bank_account,
                        debit=0.0,
                        credit=fee_company,
                        label=fee_label,
                        currency=transaction_currency_id,
                        amount_currency=-fee,
                    )
                    await fee_entry.post()

            # Post the surcharge/discount adjustment, if any. The customer paid
            # base_amount + adjustment; the Payment above settled base_amount against the
            # invoice, so this leg books the adjustment against the same cash account:
            #   surcharge (+): Dr cash, Cr bank charges  (recovers the processing fee);
            #   discount  (−): Dr sales discount, Cr cash.
            if not money_is_zero(adjustment, self.currency) and company:
                Account = get_model("Account")
                role = "bank_charges" if adjustment > 0 else "sales_discount"
                adj_account = await Account.resolve_role(role, company_id=company.id, required=False)
                await payment_journal.fetch_related("default_account")
                use_outstanding_adj = self.is_ach or await get_model("Configuration").use_outstanding_for(company.id)
                cash_account = (
                    await payment_journal.resolve_outstanding_account(payment_type)
                    if use_outstanding_adj
                    else payment_journal.default_account
                )
                if adj_account and cash_account:
                    JournalEntry = get_model("JournalEntry")
                    JournalEntryLine = get_model("JournalEntryLine")
                    adj_entry = await JournalEntry.create(
                        journal=payment_journal,
                        date=datetime.now().date(),
                        currency=self.currency.id if self.currency else None,
                        company=company.id,
                        state="Draft",
                    )
                    mag = round_money(abs(adjustment), self.currency)
                    mag_company = _company_amount(mag)
                    label = (
                        f"Card surcharge - {self.reference}"
                        if adjustment > 0
                        else f"Payment discount - {self.reference}"
                    )
                    # surcharge: Dr cash / Cr bank_charges. discount: Dr sales_discount / Cr cash.
                    dr, cr = (cash_account, adj_account) if adjustment > 0 else (adj_account, cash_account)
                    await JournalEntryLine.create(
                        entry=adj_entry, account=dr, debit=mag_company, credit=0.0, label=label,
                        currency=transaction_currency_id, amount_currency=mag,
                    )
                    await JournalEntryLine.create(
                        entry=adj_entry, account=cr, debit=0.0, credit=mag_company, label=label,
                        currency=transaction_currency_id, amount_currency=-mag,
                    )
                    await adj_entry.post()
                elif not adj_account:
                    logger.warning(
                        f"Transaction {self.reference}: no {role} account resolved; skipping "
                        f"{adjustment} adjustment. Map it in Setup → Key Accounts."
                    )

            # Settle the document through the one settlement engine. Matching here by hand
            # paired the document-currency face amount against COMPANY-currency residuals,
            # so a foreign invoice paid in full read Partially Paid with a phantom balance,
            # and the exchange difference between the invoice's rate and today's was never
            # booked. `apply_to_document` converts, matches on the document's own control
            # account, and books the realized difference. The Payment is the invoice FACE
            # (base_amount); the adjustment was booked separately above.
            if self.financial_document:
                await payment.apply_to_document(self.financial_document)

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

    # Return codes that mean the bank account / authorization is permanently bad, so
    # the saved mandate must be revoked (never auto-retry). One catalogue for every ACH
    # module — see invoicing's `_ach`.
    _HARD_RETURN_CODES = MANDATE_REVOKING_CODES

    async def _reverse_for_return(self):
        """A debit whose funds were already recorded did not arrive. Reverse its financial
        effect (unwind the Payment's GL + reconciliation, re-open the document) and revoke
        the mandate when the failure is a permanent bank return.

        Covers both ways that happens: a bank return of a settled debit, and a debit that
        fails before settling. Either way the Payment may have been posted days ago and the
        document already marked paid — this is the late-reversal path instant rails never
        need.
        """
        await self.fetch_related("payment", "payment_token", "financial_document")

        # Reverse the accounting Payment. Cancelling it deletes its reconciliations and
        # cancels its journal entry — re-opening the invoice. The confirming actor (a
        # webhook) has no accounting access, so elevate this trusted side-effect.
        if self.payment and self.payment.state != "Cancelled":
            with elevate():
                await self.payment.cancel()

        # The reconcile above is enough: `compute_totals` declares `entry__lines__amount_residual`
        # and `compute_payment_status` declares `total_due`, so the cascade recomputes and
        # persists both on its own. Recomputing by hand here dates from a time when that
        # chain stopped one model short; it does not any more.

        # Revoke the mandate on a hard return so it is never auto-charged again.
        code = (self.return_code or "").upper()
        if self.payment_token and code in self._HARD_RETURN_CODES:
            if self.payment_token.state == "Active":
                self.payment_token.state = "Revoked"
                await self.payment_token.save()

        logger.info(
            "Transaction %s: debit did not arrive (%s %s %s) — payment reversed%s",
            self.reference,
            self.state,
            self.return_code or "",
            self.return_reason or "",
            ", mandate revoked" if code in self._HARD_RETURN_CODES else "",
        )

    async def _reverse_sale(self, dispute_fee: float = 0.0):
        """Reverse a refunded / charged-back sale in the GL.

        Two effects, so the books stay correct: (1) return the cash — cancel the
        payment, undoing its GL + reconciliation; (2) reverse the revenue AND tax —
        post a credit note cloned from the invoice. A chargeback additionally
        expenses the dispute fee. Runs elevated: the confirming actor is a webhook
        with no accounting access. Idempotent — a second refund/dispute event for
        the same transaction won't cancel twice or raise a second credit note."""
        await self.fetch_related("payment", "financial_document")
        with elevate():
            if self.payment and self.payment.state != "Cancelled":
                await self.payment.cancel()
            await self._post_reversal_credit_note()
            if dispute_fee and dispute_fee > 0:
                await self._book_dispute_fee(dispute_fee)
            # The reconcile above is enough: `compute_totals` declares `entry__lines__amount_residual`
            # and `compute_payment_status` declares `total_due`, so the cascade recomputes and
            # persists both on its own. Recomputing by hand here dates from a time when that
            # chain stopped one model short; it does not any more.

    async def _post_reversal_credit_note(self):
        """Clone the linked invoice into a posted Credit Note (Dr Revenue / Dr Tax /
        Cr AR) so a refund reverses the sale, not just the cash. One per invoice."""
        await self.fetch_related("financial_document")
        inv = self.financial_document
        if not inv or inv.type != "Customer Invoice" or inv.state != "Posted":
            return None
        FinancialDocument = get_model("FinancialDocument")
        # Guard against a second reversal for the same invoice.
        existing = await FinancialDocument.filter(
            type="Credit Note", source_document=inv.number,
        ).first()
        if existing:
            return existing
        reversal = await inv.clone()
        reversal.type = "Credit Note"
        reversal.date = datetime.now().date()
        reversal.reference = f"Reversal of {inv.number}"
        reversal.source_document = inv.number
        # Why it is issued — stated where the country requires it (InvoiceRegime).
        reversal.credit_reason = t("Payment refunded ({reference})", reference=self.reference or inv.number)
        await reversal.save()
        await reversal.post()
        return reversal

    async def _book_dispute_fee(self, fee: float):
        """Expense a chargeback dispute fee: Dr bank charges / Cr the payment's cash
        account (same treatment as a processing fee)."""
        await self.fetch_related("company", "integration", "currency")
        company = self.company
        payment_journal, scoped_fee_account = await self._resolve_integration_accounts(company)
        if not payment_journal:
            Journal = get_model("Journal")
            payment_journal = await Journal.resolve_default(
                company.id if company else None, ["Bank", "Cash"]
            )
        if not payment_journal:
            logger.warning("Transaction %s: no journal for dispute fee %s", self.reference, fee)
            return
        Account = get_model("Account")
        fee_account = scoped_fee_account or await Account.resolve_role(
            "bank_charges", company_id=company.id if company else None, required=False,
        )
        await payment_journal.fetch_related("default_account")
        use_outstanding = self.is_ach or await get_model("Configuration").use_outstanding_for(company.id if company else None)
        cash_account = (
            await payment_journal.resolve_outstanding_account("Receive")
            if use_outstanding else payment_journal.default_account
        )
        if not fee_account or not cash_account:
            logger.warning("Transaction %s: no account for dispute fee %s", self.reference, fee)
            return
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        entry = await JournalEntry.create(
            journal=payment_journal, date=datetime.now().date(),
            currency=self.currency.id if self.currency else None,
            company=company.id if company else None, state="Draft",
        )
        label = f"Chargeback dispute fee - {self.reference}"
        await JournalEntryLine.create(entry=entry, account=fee_account, debit=fee, credit=0.0, label=label)
        await JournalEntryLine.create(entry=entry, account=cash_account, debit=0.0, credit=fee, label=label)
        await entry.post()

    async def _on_payment_success(self):
        """
        Handle document-specific actions after successful payment.
        Called when transaction state changes to Captured.
        """
        # Handle SaleOrder confirmation with signature
        if self.document_model == "SaleOrder" and self.document_id:
            await self._link_payment_to_sale_order()
            await self._confirm_sale_order()

    async def _link_payment_to_sale_order(self):
        """Tie the recorded Payment to the order it paid for.

        A payment taken against an order (Accept & Pay on a quote, a webshop checkout)
        happens BEFORE any invoice exists, so it posts as an unallocated customer payment.
        Without this link, invoicing the order later produces an invoice reading fully
        unpaid beside a credit on the customer's account, reconcilable only by hand.
        `FinancialDocument.post` reads it and allocates automatically.

        `sale_order` is contributed to Payment by the `sales` module, which is necessarily
        installed whenever a transaction names a SaleOrder — this branch cannot be reached
        otherwise.
        """
        await self.fetch_related("payment")
        if not self.payment or self.payment.sale_order_id:
            return
        with elevate():
            await self.payment.update(sale_order=self.document_id)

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

        # Only an order still awaiting acceptance is confirmed — a quote, whether or not it
        # has been emailed ("Sent"). Checking "Quote" alone left every emailed quote paid but
        # unconfirmed: the money was taken and nothing was delivered.
        if order.state not in ("Quote", "Sent"):
            logger.info(f"Transaction {self.reference}: SaleOrder {self.document_id} already in state {order.state}")
            return

        # Confirm only when what was captured covers what the order requires of a payment
        # (`amount_payment_must_cover`): a cart's whole CURRENT total. Its total can move
        # after the transaction was created, so the comparison is made here, at capture,
        # against every captured payment on the order — surcharges excluded, since they pay
        # the payment method, not the goods.
        required = await order.amount_payment_must_cover()
        if required > 0:
            await order.fetch_related("currency")
            captured = await type(self).filter(
                document_model="SaleOrder", document_id=order.id, state="Captured",
            ).all()
            paid = round_money(
                sum(float(tx.amount) - float(tx.payment_adjustment) for tx in captured),
                order.currency,
            )
            if paid < required and not money_is_zero(required - paid, order.currency):
                number_format = await ambient_number_locale()
                await get_model("Message").create_message(
                    body=t(
                        "Payment {reference} of {paid} was received, but the order total is "
                        "{total}, so the order was not confirmed. Collect the difference or "
                        "refund the payment.",
                        reference=self.reference,
                        paid=format_monetary(paid, order.currency, locale=number_format),
                        total=format_monetary(required, order.currency, locale=number_format),
                    ),
                    subject=t("Paid less than the order total"),
                    author=None,
                    message_type="Note",
                    model="SaleOrder",
                    document=order.id,
                    contacts=[],
                    attachments=[],
                )
                logger.warning(
                    "Transaction %s: SaleOrder %s not confirmed — paid %s of %s",
                    self.reference, order.id, paid, required,
                )
                return

        # Apply pending signature data if available
        pending_data = self.pending_action_data or {}
        signature_data = pending_data.get("signature_data", {})

        if signature_data:
            order.signature = signature_data.get("signature")
            order.signed_by = signature_data.get("signed_by")
            order.signed_on = utc_now() if signature_data.get("signature") else None
            await order.save()

        # Confirm the order. The payment stands whatever happens here — it was taken — so a
        # confirmation failure must not undo it; but it must not be silent either. It used to be
        # a log line only: a paid order stayed a Quote, with no delivery or procurement, and
        # nobody looking at it was told why. The attempt runs under a savepoint (a half-done
        # confirmation leaves nothing behind) and the reason goes on the order's own thread,
        # where whoever handles it will see it.
        try:
            async with savepoint():
                await order.action_confirm()
            logger.info(f"Transaction {self.reference}: SaleOrder {self.document_id} confirmed after payment")
        except Exception as e:
            logger.exception(f"Transaction {self.reference}: Failed to confirm SaleOrder {self.document_id}")
            await get_model("Message").create_message(
                body=t(
                    "Payment {reference} was received, but the order could not be confirmed "
                    "automatically: {error} Confirm it once the cause is fixed.",
                    reference=self.reference, error=str(e),
                ),
                subject=t("Paid but not confirmed"),
                author=None,
                message_type="Note",
                model="SaleOrder",
                document=self.document_id,
                contacts=[],
                attachments=[],
            )

    async def apply_ach_mandate(self, data: dict):
        """Persist a bank-debit mandate confirmed by the gateway (result of
        `confirm_ach_mandate`) as a reusable PaymentToken, and mark this transaction
        as an ACH debit against it. Returns the PaymentToken (or None if no mandate).

        Idempotent on (integration, token_reference): a re-entered flow reuses the
        existing mandate rather than duplicating it.
        """
        ref = (data or {}).get("token_reference")
        if not ref:
            return None

        await self.fetch_related("integration", "contact", "company", "financial_document")
        contact = self.contact
        company = self.company
        if self.financial_document:
            contact = contact or self.financial_document.contact
            company = company or self.financial_document.company
        if not contact:
            raise UserError("A customer is required to save a bank mandate.")

        PaymentToken = get_model("PaymentToken")
        token = await PaymentToken.filter(integration=self.integration.id, token_reference=ref).first()
        if not token:
            has_default = await PaymentToken.filter(
                integration=self.integration.id, contact=contact.id, is_default=True
            ).exists()
            token = await PaymentToken.create(
                token_reference=ref,
                mandate_reference=data.get("mandate_reference"),
                integration=self.integration.id,
                contact=contact.id,
                company=company.id if company else None,
                payment_method_type=data.get("payment_method_type", "ach"),
                payment_method_details=data.get("payment_method_details"),
                verification_status=data.get("verification_status", "Verified"),
                is_default=not has_default,
            )

        self.payment_token = token.id
        self.is_ach = True
        self.payment_method_type = "ach"
        await self.save()
        return token

    async def submit_ach(self):
        """Submit this transaction as an off-session ACH debit against its saved,
        verified mandate. Moves the transaction to Settling (funds recorded in-transit)
        — settlement or a return then arrive by webhook."""
        await self.fetch_related("integration", "payment_token")
        token = self.payment_token
        if not token:
            raise UserError("No bank mandate is attached to this transaction.")
        if token.state != "Active" or token.verification_status != "Verified":
            raise UserError("The bank account must be verified before it can be charged.")

        result = await self.integration.charge_ach(self, token, self.amount)
        await self.process_gateway_response(
            status=result.get("status"),
            gateway_reference=result.get("gateway_reference"),
            error_message=result.get("error_message"),
        )
        return self

    async def action_cancel(self):
        """Cancel a pending transaction."""
        if self.state not in ("Draft", "Pending"):
            raise UserError("Can only cancel draft or pending transactions.")

        self.state = "Cancelled"
        self.completed_at = utc_now()
        await self.save()

    async def action_refund(self, amount: float = None):
        """Initiate a refund for this transaction."""
        if self.state != "Captured":
            raise UserError("Can only refund captured transactions.")

        refund_amount = amount or self.amount
        if refund_amount > self.amount:
            raise UserError("Refund amount cannot exceed transaction amount.")

        # Through the company's payment connection, elevated: whoever may refund a payment
        # need not be able to read the integration (its credentials included). Fetched as
        # them, the relation came back unread for every such role and the refund crashed.
        with elevate():
            await self.fetch_related("integration")
            result = await self.integration.refund_transaction(self, refund_amount)

        if result.get("success"):
            self.state = "Refunded"
            self.completed_at = utc_now()

            # Log refund details. New list (not in-place mutation) so the change is
            # detected by dirty tracking and persisted — see action note above.
            existing_log = list(self.webhook_log or [])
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
                if refund_amount >= (self.amount):
                    # Full refund: return the cash AND reverse the sale (credit note
                    # reversing revenue + tax), so the books don't keep the revenue.
                    await self._reverse_sale()
                else:
                    logger.warning(
                        f"Transaction {self.reference}: partial refund of "
                        f"{refund_amount} processed at the gateway, but document "
                        f"reconciliation was not adjusted (partial-refund reversal "
                        f"not yet implemented)."
                    )

            return {"type": "notify", "color": "green", "message": "Refund processed successfully."}
        else:
            raise UserError(result.get("error_message", "Refund failed."))

    async def find_by_gateway_reference(cls, gateway_reference: str, integration_id: int = None):
        """Find a transaction by its gateway reference."""
        query = cls.filter(gateway_reference=gateway_reference)
        if integration_id:
            query = query.filter(integration=integration_id)
        return await query.first()

    # =========================================================================
    # Reconciliation sweep — the safety net under every confirmation path
    # =========================================================================

    # How long a transaction may sit unresolved before the sweep re-checks it. Long enough
    # that a customer still on the gateway's page isn't polled, short enough that a missing
    # webhook costs minutes rather than being discovered by a customer complaint.
    _RECONCILE_AFTER_MINUTES = 10

    async def cron_reconcile_pending(cls):
        """Ask each gateway what really happened to transactions we never saw resolve.

        Confirmation normally arrives by the customer's return or by webhook, and BOTH can
        be absent: the return happens once (so it cannot carry a bank settlement days
        later, and never happens at all for an off-session debit), and a webhook endpoint
        may be unconfigured, unreachable or misrouted — the default state of a fresh
        install, whose signing secret is blank. When both are missing the failure is silent
        and it is silent in two directions:

        - a card payment: money taken, no Payment posted, the document never confirmed;
        - a bank debit: worse — a submitted debit sits in Settling with its Payment already
          posted to the in-transit account and the document reading as paid, so a bank
          return that never arrives leaves money booked as received that came back.

        So the sweep covers Settling as well as Pending, and acts on terminal-bad outcomes
        (failed / returned) exactly as it does on captures — `process_gateway_response`
        owns the consequences either way and is idempotent, so a webhook that turns up
        afterwards is a no-op rather than a double post.

        A provider that cannot answer reports "unknown"; those are logged, not skipped
        silently, because "we cannot see this payment" is itself the thing an operator
        needs to know.
        """
        from datetime import timedelta

        cutoff = utc_now() - timedelta(minutes=cls._RECONCILE_AFTER_MINUTES)
        stale = (
            await cls.filter(state__in=["Pending", "Settling"], initiated_at__lt=cutoff)
            .prefetch_related("integration")
            .order_by("id ASC")
            .all()
        )
        if not stale:
            return {"checked": 0, "resolved": 0, "unknown": 0}

        checked = resolved = unknown = 0
        for txn in stale:
            if not txn.integration:
                continue
            checked += 1
            try:
                # Gateway credentials (API keys, merchant ids) are `company_scoped`, and a
                # cron runs with NO company selected — so a plain read resolves them to the
                # global default, which is empty, and every request goes out as
                # `Authorization: Bearer ` and fails. Resolve the integration for the
                # transaction's OWN company; bypass_cache re-extracts the scoped values
                # under it rather than reusing the unscoped hydration.
                integration = txn.integration
                if txn.company_id:
                    with as_company(txn.company_id):
                        scoped = (
                            await get_model("Integration")
                            .filter(id=txn.integration.id)
                            .bypass_cache()
                            .first()
                        )
                        if scoped:
                            integration = scoped
                        result = await integration.fetch_transaction_status(txn)
                else:
                    result = await integration.fetch_transaction_status(txn)
            except Exception as e:
                # One unreachable gateway must not stop the sweep for the others.
                logger.error(
                    "Reconciliation sweep: %s could not be checked: %s", txn.reference, e
                )
                unknown += 1
                continue

            status = (result or {}).get("status")
            if status in (None, "unknown"):
                unknown += 1
                logger.warning(
                    "Reconciliation sweep: %s is still unresolved and its provider cannot "
                    "report a status. Check it at the gateway.",
                    txn.reference,
                )
                continue

            # "pending"/"settling" for something already in that state is the normal
            # answer for a debit still in flight — nothing to do, and not a problem.
            target = cls._RECONCILE_STATE_FOR.get(status)
            if not target or target == txn.state:
                continue

            with elevate():
                await txn.process_gateway_response(
                    status=status,
                    gateway_reference=result.get("gateway_reference"),
                    payment_method_type=result.get("payment_method_type"),
                    error_message=result.get("error_message"),
                    return_code=result.get("return_code"),
                    return_reason=result.get("return_reason"),
                    raw_response={"source": "reconciliation_sweep"},
                )
            resolved += 1
            logger.info(
                "Reconciliation sweep: %s resolved to %s (no return/webhook had arrived).",
                txn.reference,
                status,
            )

        if unknown:
            logger.warning(
                "Reconciliation sweep: %s of %s unresolved transactions could not be "
                "checked with their gateway.",
                unknown,
                checked,
            )
        return {"checked": checked, "resolved": resolved, "unknown": unknown}

    # Gateway status → the transaction state it produces. Used to skip a re-check that
    # would be a no-op; the actual transition is process_gateway_response's job.
    _RECONCILE_STATE_FOR = {
        "captured": "Captured",
        "settling": "Settling",
        "authorized": "Authorized",
        "failed": "Failed",
        "cancelled": "Cancelled",
        "refunded": "Refunded",
        "returned": "Returned",
        "pending": "Pending",
    }
