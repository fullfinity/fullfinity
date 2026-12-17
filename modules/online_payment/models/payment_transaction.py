# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.modules.invoicing.models._ach import MANDATE_REVOKING_CODES
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.utils import compare, money_is_zero, round_float, round_money
from datetime import datetime, timedelta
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


# How long a card authorisation is assumed to stay valid when the gateway does not say. Card
# networks keep an online authorisation for about seven days.
DEFAULT_HOLD_VALIDITY = timedelta(days=7)
# How long before its expiry an uncaptured hold is released (cron_release_expiring_holds).
HOLD_RELEASE_MARGIN = timedelta(days=1)


# The states from which money can still be given back.
REFUNDABLE_STATES = ("Captured", "Partially Refunded")

# From a state in which the money is recorded, the only states an event may move it to.
# A transaction in any other state takes whatever the gateway reports.
_FORWARD_FROM = {
    "Settling": frozenset({"Settling", "Captured", "Failed", "Returned", "Refunded",
                           "Partially Refunded"}),
    "Captured": frozenset({"Captured", "Refunded", "Partially Refunded", "Returned"}),
    # Part of the money went back; only more of it can follow.
    "Partially Refunded": frozenset({"Partially Refunded", "Refunded"}),
    # An authorisation is final until it is captured or released (by us, or by the card issuer
    # when it lapses). A late event from before it — a `pending`, or the `failed` of a declined
    # first try in the same checkout — must not put it back: that would lose the record of money
    # still held on the customer's card, and nothing would ever release it.
    "Authorized": frozenset({"Authorized", "Settling", "Captured", "Cancelled", "Refunded",
                             "Partially Refunded", "Returned"}),
    "Refunded": frozenset({"Refunded"}),
    "Returned": frozenset({"Returned"}),
    # A decline is an answer. Only a later outcome replaces it — a second card succeeding in the
    # same checkout, a hold, a bank debit settling, a cancellation — never a `pending`: providers
    # send events that say nothing about the outcome after it (Stripe's `payment_intent.created`
    # came after the `payment_failed` it preceded), and a declined off-session charge put back to
    # Pending read as possibly paid, so the subscription's retries stopped charging it (#417).
    "Failed": frozenset({"Failed", "Authorized", "Settling", "Captured", "Cancelled"}),
    # A cancellation is an answer too, for the same reason: Stripe's `payment_intent.created`
    # arrived 0.2 s after the `payment_intent.canceled` it preceded and put an abandoned card
    # check back to Pending, so the customer was told their card could not be saved instead of
    # that nothing was charged (fullfinity/fullfinity#453). Only a real later outcome replaces it.
    "Cancelled": frozenset({"Cancelled", "Authorized", "Settling", "Captured"}),
}

# The states in which a transaction's money has been recorded — its Payment posted (or, for
# a bank debit, posted against the in-transit account).
_BOOKED_STATES = ("Settling", "Captured", "Partially Refunded", "Refunded")


def _job_key(txn):
    """Every background job about one transaction (reconciling it, releasing its hold) shares
    this key, so two never act on it at once."""
    return f"payment_transaction:{txn.id}"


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
    #
    # Moving `state` backwards and re-pointing `payment` are refused in `update` instead, for
    # everyone: an administrator who cleared `payment` and set a captured transaction back to
    # Pending left the reconciliation sweep to book the same money a second time.
    #
    # One exception to the frozen terms: money received with no customer linked cannot be
    # booked (`booking_issue`), and linking the customer is how it gets booked.
    _ANSWERED = ("Q(state__in=['Authorized', 'Settling', 'Captured', 'Failed', 'Cancelled', "
                 "'Partially Refunded', 'Refunded', 'Returned'])")
    _OUTCOME_FIELDS = [
        "state", "gateway_reference", "gateway_status", "error_message", "webhook_log",
        "fees", "completed_at", "settled_at", "is_ach", "return_code", "return_reason",
        "payment_method_type", "payment_method_details", "payment", "payment_token",
        "authorized_until", "refunded_amount", "booking_issue", "fee_currency", "fee_entry",
        "disputed_amount",
    ]
    _controlled_edits = [{
        "id": "transaction_answered",
        # A refund is added to a transaction long after it was answered: its rows keep moving.
        "rows": False,
        "condition": _ANSWERED + " & Q(booking_issue__isnull=True)",
        "exclusions": _OUTCOME_FIELDS,
        "message": "This payment has already been processed by the payment provider. "
        "Start a new payment to collect a different amount.",
    }, {
        "id": "transaction_not_booked",
        "rows": False,
        "condition": _ANSWERED + " & Q(booking_issue__isnull=False)",
        "exclusions": _OUTCOME_FIELDS + ["contact"],
        "message": "This payment has already been processed by the payment provider. "
        "Start a new payment to collect a different amount.",
    }]
    # A transaction books at most one Payment, whichever path reports its capture.
    _unique_together = [("payment",)]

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
            # Some of the captured money went back to the payer, and the rest can follow
            # (`refunds`); Refunded once all of it has.
            "Partially Refunded",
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

    # The currency the provider reported its fee in, when not the transaction's (Stripe's is
    # the account's settlement currency), and the entry that booked it — booked once.
    fee_currency = ManyToOne(
        "Currency",
        related_name="payment_transaction_fees",
        on_delete="SET NULL",
        description="Fee Currency",
        clone=False,
    )
    fee_entry = ManyToOne(
        "JournalEntry",
        related_name="payment_transaction_fees",
        on_delete="SET NULL",
        description="Fee Entry",
        clone=False,
    )

    # Money taken that could not be booked, and why — shown on the form until it is booked.
    booking_issue = Text(
        readonly=True,
        description="Not Booked",
        hint="Why the money this payment took is not recorded in the books yet",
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

    # What has gone back to the payer so far — the sum of `refunds`, each one booked.
    refunds = OneToMany(
        "PaymentRefund",
        related_name="transaction",
        description="Refunds",
    )
    refunded_amount = Monetary(
        description="Refunded",
        aggregate=Sum("refunds__amount", filter=Q(state="Succeeded")),
        store=True,
        currency_field="currency",
    )

    # Money held back by disputes, whatever their outcome (the Disputes tab lists each).
    disputed_amount = Monetary(
        description="Disputed",
        aggregate=Sum("disputes__amount"),
        store=True,
        currency_field="currency",
    )

    # The key an off-session charge is sent to the provider with (see PaymentToken.charge): the
    # same for a repeat of one attempt that never got recorded, so the provider replays its first
    # answer instead of taking the money twice.
    idempotency_key = Char(max_length=128, description="Idempotency Key", readonly=True, clone=False)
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

    # --- Authorise now, capture later (a payment hold) ---
    # The card is authorised for the amount with the customer present (so the bank can ask them
    # to confirm it), and the money is taken later by `capture` — or the hold released by `void`
    # — once whatever it pays for is known to happen.
    collect_billing_details = Boolean(
        default=False,
        description="Ask for Billing Address",
        hint="The gateway's payment page requires the payer's billing address (and, where it can, "
        "their tax ID), so they can be read back after the payment.",
    )
    manual_capture = Boolean(
        default=False,
        description="Authorise Only",
        hint="Hold the amount on the card when the customer pays, and take it later (Capture) or "
        "release it (Void) instead of charging at once.",
        clone=False,
    )
    authorized_until = Datetime(
        description="Hold Expires",
        hint="When the card issuer releases a hold that was never captured. It is released a day "
        "before, so a hold never lapses unnoticed.",
        clone=False,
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
        if "state" in vals or "payment" in vals:
            new_payment = vals.get("payment")
            if isinstance(new_payment, Model):
                new_payment = new_payment.id
            for record in records:
                # Recorded money only moves forward — to settlement, a refund or a bank
                # return. Writing it back to Pending re-opened it to the reconciliation sweep,
                # which booked it again.
                allowed = _FORWARD_FROM.get(record.state)
                # The one way back: a refund the provider failed puts the money back on the
                # payment (`_reverse_refund`).
                reversing = record.ctx.get("refund_reversal") and vals.get("state") in (
                    "Captured", "Partially Refunded")
                if ("state" in vals and allowed is not None and vals["state"] not in allowed
                        and not reversing):
                    raise ValidationError(t(
                        "A payment that is {state} cannot be set back to {new_state}.",
                        state=record.state, new_state=vals["state"]))
                # The Payment a capture booked is its record in the books; pointing the
                # transaction elsewhere (or nowhere) lets the same money be booked twice.
                if "payment" in vals and record.payment_id and new_payment != record.payment_id:
                    raise ValidationError(t(
                        "This payment is already in the books; its payment record cannot be changed."))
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
        # Refused before the customer is sent anywhere: a gateway that cannot hold would take
        # the money at once, which is exactly what asking for a hold was meant to avoid.
        if self.manual_capture and not await self.integration.supports_manual_capture():
            raise UserError(t("{provider} cannot hold a payment to take later.",
                              provider=self.integration.name))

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
        authorized_until=None,
        refund_amount: float = None,
        refund_reference: str = None,
        refunded_total: float = None,
        refunds: list = None,
        dispute: dict = None,
        fee_currency: str = None,
    ):
        """
        Process a response from the payment gateway (webhook or return).

        `authorized_until` is when the gateway says an authorisation lapses, when it says so.

        A `refunded` status says money went back, and how much is read from what the
        provider reported: `refund_amount` for one refund (with its id, `refund_reference`,
        which keeps a refund already booked from being booked again), or `refunded_total`,
        everything refunded on the payment so far. Reporting neither means the whole of it.

        `refunds` reports refunds one by one — `[{"reference", "amount", "status"}]` — each
        booked once by its id, and reversed if it failed (`_apply_reported_refund`). `dispute`
        reports a dispute's progress (`_apply_dispute`). Either leaves the state to them.

        `fees` is in `fee_currency` (an ISO code) when given — a provider's settlement currency
        — else in the transaction's.
        """
        # Every report holds this row until its work commits, and reads the state and Payment
        # afresh. The browser's return and the provider's webhook report one capture about a
        # second apart; each used to read Pending from its own copy, so each posted a Payment
        # and a fee. Now the second waits, then finds the capture booked and books nothing. The
        # Refund button takes the same lock, so its refund and the provider's notification of
        # it take turns too.
        await self._lock_row()

        # Processor fee (e.g. Stripe's), when the gateway reported one. Recorded so
        # _create_payment_record books it as an expense and cash lands net of fee.
        if fees is not None:
            self.fees = fees
            currency = (await get_model("Currency").filter(name=fee_currency.upper()).first()
                        if fee_currency else None)
            self.fee_currency = currency.id if currency else self.currency_id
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
        if refunds is not None or dispute is not None:
            # A refund or dispute report moves the money, not the capture: its own booking
            # decides what the transaction reads.
            new_state = self.state

        # Gateways deliver events out of order and retry them, so a late `pending` or
        # `authorized` can arrive after the capture it preceded. Once money is recorded the
        # state only moves forward — to settlement, a refund or a bank return; anything else
        # is a stale event and changes nothing (it used to put a captured, booked payment
        # back to Pending, where the reconciliation sweep then treated it as unconfirmed).
        forward_only = _FORWARD_FROM.get(self.state)
        if forward_only is not None and new_state not in forward_only:
            new_state = self.state

        # A refund is booked by `_record_refund`, which also decides between Partially
        # Refunded and Refunded from what is left. So the state is left where it is here,
        # and a refund already booked (the Refund button's own, then the provider's
        # notification of it) books nothing.
        refund_to_book = 0.0
        if new_state == "Refunded" and self.state != "Refunded":
            refund_to_book = await self._reported_refund(refund_amount, refund_reference, refunded_total)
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
        # A hold lapses at the card issuer after a while. The gateway's own deadline when it
        # gave one; otherwise the common card window, so the release sweep still sees it.
        if new_state == "Authorized" and self.manual_capture:
            if authorized_until:
                self.authorized_until = authorized_until
            elif not self.authorized_until:
                self.authorized_until = utc_now() + DEFAULT_HOLD_VALIDITY

        await self.save()

        # A hold taken to charge the card later stores the card now, while the customer is
        # here: what it pays for may start days later, and every period after it is charged
        # off-session from that card.
        if new_state == "Authorized" and old_state != "Authorized" and self.manual_capture:
            await self._save_payment_token()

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

        # A refund or card chargeback gives money back and takes the sale back with it: an
        # outgoing payment and a credit note for that amount (a chargeback also expenses its
        # dispute fee). The same booking whether it came from the Refund button or here.
        if refund_to_book > 0:
            await self._record_refund(
                refund_to_book,
                gateway_reference=refund_reference,
                kind="Refund" if dispute_fee is None else "Chargeback",
                dispute_fee=dispute_fee or 0.0,
            )

        for report in refunds or []:
            await self._apply_reported_refund(report)
        if dispute:
            await self._apply_dispute(dispute)

        # Update payment link if applicable (a link is spent once funds are confirmed)
        if self.payment_link and new_state in funds_states and old_state not in funds_states:
            await self.fetch_related("payment_link")
            await self.payment_link.mark_used()

    async def _integration_for(self, company):
        """The integration with its `company_scoped` settings read for `company`. Payment
        posting runs from a webhook or a job with no company selected, so a plain read would
        resolve them to the global default instead of this company's."""
        await self.fetch_related("integration")
        if not self.integration or not company:
            return self.integration
        with as_company(company.id):
            return await get_model("Integration").filter(
                id=self.integration.id).bypass_cache().first() or self.integration

    async def _payment_journal(self, company):
        """The journal this transaction's money is booked in: the integration's Payment Journal
        for the company, else the company's bank or cash journal. The one answer — every
        posting (the payment, its fee, a dispute) asks here."""
        integration = await self._integration_for(company)
        if integration:
            await integration.fetch_related("payment_journal")
            if integration.payment_journal:
                return integration.payment_journal
        return await get_model("Journal").resolve_default(
            company.id if company else None, ["Bank", "Cash"])

    async def _fee_account(self, company):
        """The account a provider's fee is expensed to: the integration's Transaction Fee
        Account for the company, else the chart's bank charges account. One answer for
        processing and dispute fees alike."""
        integration = await self._integration_for(company)
        if integration:
            await integration.fetch_related("payment_fee_account")
            if integration.payment_fee_account:
                return integration.payment_fee_account
        return await get_model("Account").resolve_role(
            "bank_charges", company_id=company.id if company else None, required=False)

    async def _cash_account(self, journal, company, direction="Receive"):
        """Where this transaction's money sits in `journal`: the in-transit (outstanding)
        account when the company books receipts through it, or a bank debit is still
        settling; else the bank account itself."""
        await journal.fetch_related("default_account")
        use_outstanding = self.is_ach or await get_model("Configuration").use_outstanding_for(
            company.id if company else None)
        if use_outstanding:
            return await journal.resolve_outstanding_account(direction)
        return journal.default_account

    async def _in_company_currency(self, amount: float, currency_id, company, on_date):
        """`amount`, given in `currency_id`, in the company's currency. In the transaction's own
        currency it is valued at the rate its Payment was booked at, so a fee reduces the cash
        that payment booked by exactly what it is; in any other (a provider's settlement
        currency) it is converted at the day's rate; in the company's it is taken as it is."""
        await company.fetch_related("currency")
        rounding = company.currency.rounding if company.currency else 0.01
        if not currency_id or currency_id == company.currency_id:
            return round_float(amount, rounding=rounding)
        if currency_id == self.currency_id:
            await self.fetch_related("payment")
            rate = float(self.payment.exchange_rate or 1.0) if self.payment else None
            if rate:
                return round_float(amount * rate, rounding=rounding)
        converted = await get_model("CurrencyRate").convert(
            amount, currency_id, company.currency_id, company.id, on_date)
        return round_float(converted, rounding=rounding)

    async def _post_entry(self, journal, company, label, legs, currency_id=None):
        """Post one journal entry of `legs` — `(account, signed amount, contact)`, positive a
        debit — given in `currency_id` (the transaction's when omitted), booked in the
        company's currency and carrying the foreign amount alongside. Returns the entry."""
        currency_id = currency_id or self.currency_id
        today = await company_today(company.id)
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        entry = (await JournalEntry.create(
            journal=journal, date=today, currency=currency_id, company=company.id, state="Draft",
        ))[0]
        for account, amount, contact in legs:
            value = await self._in_company_currency(abs(amount), currency_id, company, today)
            await JournalEntryLine.create(
                entry=entry, account=account, contact=contact.id if contact else None,
                debit=value if amount > 0 else 0.0, credit=value if amount < 0 else 0.0,
                label=label, currency=currency_id, amount_currency=amount,
            )
        await entry.post()
        return entry

    async def _book_fee(self, payment=None):
        """Expense the provider's processing fee, once: Dr the fee account, Cr the cash the
        payment booked, so that cash reads what the provider actually pays out. The fee is in
        `fee_currency` when the provider said which (Stripe reports it in the account's
        settlement currency), else in the transaction's. Booked once — `fee_entry` remembers
        it — whether it came with the capture or was read from the provider afterwards."""
        fee = float(self.fees)
        if fee <= 0 or self.fee_entry_id:
            return
        await self.fetch_related("payment", "company", "financial_document")
        payment = payment or self.payment
        if not payment:
            return
        await payment.fetch_related("journal", "company")
        company = payment.company
        fee_account = await self._fee_account(company)
        cash_account = await self._cash_account(payment.journal, company, payment.type)
        if not fee_account or not cash_account:
            await self._booking_blocked(t(
                "The provider's fee could not be booked: there is no bank charges account. "
                "Map one in Setup → Key Accounts."))
            return
        with elevate():
            entry = await self._post_entry(
                payment.journal, company, f"Payment fee - {self.reference}",
                [(fee_account, fee, None), (cash_account, -fee, None)],
                currency_id=self.fee_currency_id or self.currency_id,
            )
            self.fee_entry = entry.id
            await self.save()

    async def fetch_fee_job(self):
        """Ask the provider for the fee of a capture it did not report one with, and book it —
        a background job. Card payments through a hosted page or an embedded form report no
        fee on the capture itself; the provider's own record of the charge has it."""
        txn = await type(self).filter(id=self.id).first()
        if txn is None or txn.fee_entry_id or not txn.payment_id:
            return
        integration = await txn._integration_for(await txn._company())
        reported = await integration.fetch_transaction_fee(txn) if integration else None
        if not reported:
            return
        txn.fees = reported["fee"]
        currency = (await get_model("Currency").filter(name=reported["currency"].upper()).first()
                    if reported.get("currency") else None)
        txn.fee_currency = currency.id if currency else txn.currency_id
        await txn.save()
        await txn._book_fee()

    async def _company(self):
        """The company this transaction's money belongs to: its document's, else its own."""
        await self.fetch_related("financial_document", "financial_document__company", "company")
        if self.financial_document and self.financial_document.company:
            return self.financial_document.company
        return self.company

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
            await self._booking_blocked(t(
                "The money was received, but no customer is linked to this payment, so it is "
                "not in the books yet. Link the customer, then press Book Payment."))
            return

        payment_journal = await self._payment_journal(company)

        if not payment_journal:
            await self._booking_blocked(t(
                "The money was received, but there is no bank or cash journal to record it in, "
                "so it is not in the books yet. Create one, then press Book Payment."))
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
                # The company's day, not the server's: a payment captured on a New York
                # evening is not tomorrow's (nor, at a month's end, next period's).
                date=await company_today(company.id if company else None),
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
            self.booking_issue = None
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

            # The provider's transaction fee, when it reported one with the capture. A fee it
            # reports later (read from its own records after the capture) is booked by the same
            # step, once.
            await self._book_fee(payment)
            if float(self.fees) <= 0:
                integration = await self._integration_for(company)
                if integration and await integration.fee_reported_later():
                    await enqueue(self.fetch_fee_job, key=f"payment-fee:{self.id}", attempts=3)

            # Post the surcharge/discount adjustment, if any. The customer paid
            # base_amount + adjustment; the Payment above settled base_amount against the
            # invoice, so this leg books the adjustment against the same cash account.
            await self._post_adjustment(payment, adjustment, force_outstanding=self.is_ach)

            # Settle the document through the one settlement engine. Matching here by hand
            # paired the document-currency face amount against COMPANY-currency residuals,
            # so a foreign invoice paid in full read Partially Paid with a phantom balance,
            # and the exchange difference between the invoice's rate and today's was never
            # booked. `apply_to_document` converts, matches on the document's own control
            # account, and books the realized difference. The Payment is the invoice FACE
            # (base_amount); the adjustment was booked separately above.
            if self.financial_document:
                await payment.apply_to_document(self.financial_document)

    async def _booking_blocked(self, reason: str):
        """Money was taken but cannot be booked. Say so ON the transaction, where its list's
        Not Booked filter and the form show it, not only in a log nobody reads — a capture with
        no Payment used to read Captured and look finished."""
        logger.error("Transaction %s was not booked: %s", self.reference, reason)
        with elevate():
            self.booking_issue = reason
            await self.save()

    async def action_book_payment(self):
        """Book what a received payment could not book when it arrived — the payment itself, or
        its fee — once what was missing (its customer, a bank journal, an account) is there. Locks the row like every other
        change, so it cannot book a Payment a moment after another path did."""
        await self._lock_row()
        if self.state not in _BOOKED_STATES:
            raise UserError(t("Only a payment whose money was received can be booked."))
        with elevate():
            self.booking_issue = None
            await self.save()
        if not self.payment:
            await self._create_payment_record()
        elif float(self.fees) > 0 and not self.fee_entry_id:
            await self._book_fee()
        if self.booking_issue or not self.payment:
            raise UserError(self.booking_issue or t("This payment could not be booked."))
        return {"type": "notify", "color": "green", "message": t("The payment is now in the books.")}

    async def _post_adjustment(self, payment, adjustment: float, force_outstanding=False, reverse=False):
        """Book the surcharge (+) or payment-method discount (−) `adjustment`, in the
        transaction's currency, against `payment`'s cash account and at its rate:

          surcharge: Dr cash, Cr bank charges   (recovers the processing fee);
          discount:  Dr sales discount, Cr cash.

        `reverse` books the opposite, for the share of it a refund gives back."""
        await payment.fetch_related("journal", "company", "company__currency", "currency")
        company = payment.company
        if money_is_zero(adjustment, self.currency) or not company:
            return
        Account = get_model("Account")
        role = "bank_charges" if adjustment > 0 else "sales_discount"
        adj_account = await Account.resolve_role(role, company_id=company.id, required=False)
        if not adj_account:
            logger.warning(
                f"Transaction {self.reference}: no {role} account resolved; skipping "
                f"{adjustment} adjustment. Map it in Setup → Key Accounts."
            )
            return
        journal = payment.journal
        await journal.fetch_related("default_account")
        use_outstanding = force_outstanding or await get_model("Configuration").use_outstanding_for(company.id)
        cash_account = (
            await journal.resolve_outstanding_account(payment.type)
            if use_outstanding
            else journal.default_account
        )
        if not cash_account:
            return
        company_rounding = company.currency.rounding if company.currency else 0.01
        mag = round_money(abs(adjustment), self.currency)
        mag_company = round_float(mag * float(payment.exchange_rate or 1.0), rounding=company_rounding)
        currency_id = payment.currency.id if payment.currency else None
        if adjustment > 0:
            label = f"Card surcharge - {self.reference}"
            dr, cr = cash_account, adj_account
        else:
            label = f"Payment discount - {self.reference}"
            dr, cr = adj_account, cash_account
        if reverse:
            label = f"Refund of {label[0].lower()}{label[1:]}"
            dr, cr = cr, dr
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        entry = await JournalEntry.create(
            journal=journal,
            date=payment.date or await company_today(company.id),
            currency=currency_id,
            company=company.id,
            state="Draft",
        )
        await JournalEntryLine.create(
            entry=entry, account=dr, debit=mag_company, credit=0.0, label=label,
            currency=currency_id, amount_currency=mag,
        )
        await JournalEntryLine.create(
            entry=entry, account=cr, debit=0.0, credit=mag_company, label=label,
            currency=currency_id, amount_currency=-mag,
        )
        await entry.post()

    async def billing_details(self) -> dict:
        """The billing address and tax IDs the payer gave on the gateway's page for this attempt
        (see `PaymentIntegration.billing_details`), or {}."""
        await self.fetch_related("integration")
        if not self.integration or not self.gateway_reference:
            return {}
        return await self.integration.billing_details(self.gateway_reference)

    async def saved_payment_method(self):
        """The PaymentToken this attempt saved for later charges — storing it now if the
        customer asked for it to be saved and it has not been yet — or None."""
        await self._save_payment_token()
        await self.fetch_related("payment_token")
        return self.payment_token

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

    # =========================================================================
    # Refunds — any number of parts up to what was captured, each one booked
    # =========================================================================

    async def _lock_row(self):
        """Hold this transaction's row until the work commits, and read its state and Payment
        afresh. Everything that moves a transaction takes it — a gateway report, the Refund
        button, a capture or release — so two of them take turns, and the second sees what
        the first did (a capture already booked, a refund already recorded)."""
        with elevate():
            locked = await get_model("PaymentTransaction").filter(id=self.id).select_for_update().bypass_cache().first()
        if locked:
            if locked.state != self.state:
                self.state = locked.state
            if locked.payment_id != self.payment_id:
                self.payment = locked.payment_id

    async def refundable_amount(self) -> float:
        """What can still go back to the payer: the amount captured less every refund
        booked. Read from the refunds themselves, not the stored total, so two refunds a
        moment apart each see the other."""
        await self.fetch_related("currency")
        with elevate():
            refunds = await get_model("PaymentRefund").filter(transaction=self.id, state="Succeeded").all()
        refunded = sum(float(refund.amount) for refund in refunds)
        return max(0.0, round_money(float(self.amount) - refunded, self.currency))

    async def refund_idempotency_key(self) -> str:
        """The key a provider is sent with a refund: one per refund of this transaction.

        A retry of the same refund (after a timeout) is sent before anything was booked,
        so it carries the same key and the provider replays its first answer instead of
        paying out twice. The next refund comes after one is booked, so it gets a new key —
        keyed on the transaction alone, or on its amount, a second refund of the same size
        was answered with the first and nothing went back."""
        with elevate():
            done = await get_model("PaymentRefund").filter(transaction=self.id).count()
        return f"{self.reference}-refund-{done + 1}"

    async def _reported_refund(self, refund_amount, refund_reference, refunded_total) -> float:
        """How much of a refund the provider reported is not booked yet."""
        if refund_reference:
            with elevate():
                if await get_model("PaymentRefund").filter(
                    transaction=self.id, gateway_reference=refund_reference
                ).exists():
                    return 0.0
        remaining = await self.refundable_amount()
        if refund_amount is not None:
            amount = float(refund_amount)
        elif refunded_total is not None:
            # Everything refunded so far, as the provider counts it: what we have not booked
            # of it is what is new.
            amount = float(refunded_total) - (float(self.amount) - remaining)
        else:
            amount = remaining
        amount = round_money(min(amount, remaining), self.currency)
        return amount if amount > 0 and not money_is_zero(amount, self.currency) else 0.0

    async def _record_refund(self, amount: float, gateway_reference: str = None, kind: str = "Refund",
                             dispute_fee: float = 0.0):
        """Book `amount` (in the transaction's currency) going back to the payer.

        The books then say what happened: an outgoing payment for the amount, and a credit
        note for it taking back the sale — its tax apportioned by the invoice's own lines —
        with the two reconciled to each other. Money the payment had not yet been applied
        to anything (a prepayment) is simply returned, with no sale to take back. The
        transaction becomes Partially Refunded, or Refunded once nothing is left.

        Runs elevated: whoever reports it — the Refund button, a webhook — need hold no
        accounting rights. Returns the PaymentRefund, or None when it is already booked.
        """
        PaymentRefund = get_model("PaymentRefund")
        await self.fetch_related("currency")
        with elevate():
            if gateway_reference and await PaymentRefund.filter(
                transaction=self.id, gateway_reference=gateway_reference
            ).exists():
                return None
            remaining = await self.refundable_amount()
            amount = round_money(min(float(amount), remaining), self.currency)
            if amount <= 0 or money_is_zero(amount, self.currency):
                return None
            final = money_is_zero(remaining - amount, self.currency)

            # The surcharge or discount the payment carried goes back in proportion; the last
            # refund takes exactly what is left of it, so the parts add up to the whole.
            prior = await PaymentRefund.filter(transaction=self.id, state="Succeeded").all()
            adjustment = round_money(float(self.payment_adjustment), self.currency)
            if final:
                adjustment_share = adjustment - sum(float(r.adjustment_amount) for r in prior)
            elif float(self.amount):
                adjustment_share = adjustment * amount / float(self.amount)
            else:
                adjustment_share = 0.0
            adjustment_share = round_money(adjustment_share, self.currency)

            refund = (await PaymentRefund.create(
                transaction=self.id,
                amount=amount,
                adjustment_amount=adjustment_share,
                kind=kind,
                gateway_reference=gateway_reference,
                dispute_fee=dispute_fee or 0.0,
            ))[0]

            self.state = "Refunded" if final else "Partially Refunded"
            if final:
                self.completed_at = utc_now()
            # New list (not in-place mutation) so dirty tracking sees the change.
            log = list(self.webhook_log or [])
            log.append({
                "timestamp": datetime.now().isoformat(),
                "type": "refund" if kind == "Refund" else "chargeback",
                "amount": amount,
                "reference": gateway_reference,
            })
            self.webhook_log = log
            await self.save()

            await self._book_refund(refund, round_money(amount - adjustment_share, self.currency),
                                    adjustment_share, final)
            if dispute_fee and dispute_fee > 0:
                await self._book_dispute_fee(dispute_fee)
        return refund

    async def _book_refund(self, refund, face: float, adjustment_share: float, final: bool):
        """The books for one refund: `face` settles what the payment paid, the
        `adjustment_share` returns its surcharge/discount."""
        await self.fetch_related("payment", "financial_document", "company", "currency")
        payment = self.payment if self.payment and self.payment.state == "Posted" else None
        today = await company_today(self.company_id)

        # What the payment has not been applied to yet is returned first — a prepayment for
        # an order not invoiced, the part of a payment larger than the invoice. Only the
        # rest takes back a sale.
        from_unapplied = 0.0
        if payment:
            unapplied = await payment.unallocated_amount()
            from_unapplied = round_money(min(face, unapplied), self.currency)
        to_credit = round_money(face - from_unapplied, self.currency)

        credit_notes = []
        if to_credit > 0:
            for invoice, share in await self._credit_shares(payment, to_credit, final, today):
                credit_notes.append(await self._post_refund_credit_note(invoice, share))
        if credit_notes:
            await refund.update(credit_notes=[["link", [note.id for note in credit_notes]]])

        if not payment:
            # Nothing was booked as received (the provider refunded a payment whose capture
            # we never heard of), so no money goes out either: the credit note closes the
            # invoice it reverses.
            for note in credit_notes:
                await self._apply_credit_note(note)
            return

        await payment.fetch_related("journal", "contact", "currency", "company")
        refund_payment = (await get_model("Payment").create(
            date=today,
            contact=payment.contact.id,
            journal=payment.journal.id,
            company=payment.company.id,
            total_amount=face,
            currency=payment.currency.id if payment.currency else None,
            type="Send" if payment.type == "Receive" else "Receive",
            partner_type=payment.partner_type,
            # Raised for what it settles, so it sits on the same control account.
            financial_document=credit_notes[0].id if credit_notes else payment.financial_document_id,
            memo=f"Online refund - {self.reference}",
        ))[0]
        await refund_payment.post()
        await refund.update(payment=refund_payment.id)

        if from_unapplied > 0:
            await self._match_refund_to_payment(refund_payment, payment, from_unapplied, today)
        for note in credit_notes:
            await refund_payment.apply_to_document(note)
        if not money_is_zero(adjustment_share, self.currency):
            await self._post_adjustment(refund_payment, adjustment_share, reverse=True)

    async def _settled_invoices(self, payment):
        """The posted customer invoices `payment` settled, each with what it applied to it in
        the invoice's own currency — in the order they were settled."""
        await payment.fetch_related("entry", "entry__lines", "entry__lines__account")
        control = [
            line.id for line in (payment.entry.lines if payment.entry else []) or []
            if line.account and line.account.type in ("Receivable", "Payable")
        ]
        if not control:
            return []
        matches = await get_model("Reconciliation").filter(
            Q(debit_line__in=control) | Q(credit_line__in=control)
        ).order_by("id ASC").all()
        other = {}
        for match in matches:
            line_id = match.credit_line_id if match.debit_line_id in control else match.debit_line_id
            other.setdefault(line_id, []).append(match)
        lines = await get_model("JournalEntryLine").filter(id__in=list(other)).all()
        entry_of = {line.id: line.entry_id for line in lines}
        documents = await get_model("FinancialDocument").filter(
            entry__in=list(set(entry_of.values())), type="Customer Invoice", state="Posted",
        ).prefetch_related("currency").all()
        by_entry = {document.entry_id: document for document in documents}
        applied = {}
        order = []
        for line_id, line_matches in other.items():
            document = by_entry.get(entry_of.get(line_id))
            if not document:
                continue
            for match in line_matches:
                if match.amount_currency is not None and match.currency_id == document.currency_id:
                    value = abs(float(match.amount_currency))
                else:
                    value = float(match.amount) / (float(document.exchange_rate or 1.0) or 1.0)
                if document.id not in applied:
                    order.append(document)
                    applied[document.id] = 0.0
                applied[document.id] += value
        return [(document, round_money(applied[document.id], document.currency)) for document in order]

    async def _credit_shares(self, payment, amount: float, final: bool, today):
        """Which invoices `amount` (transaction currency) takes back, and how much of each in
        the invoice's currency: in proportion to what is still uncredited on each of them —
        what the payment paid on it, less what this transaction's earlier refunds credited."""
        if payment:
            settled = await self._settled_invoices(payment)
        else:
            invoice = self.financial_document
            settled = []
            if invoice and invoice.type == "Customer Invoice" and invoice.state == "Posted":
                await invoice.fetch_related("currency")
                settled = [(invoice, float(invoice.total_amount))]
        if not settled:
            if not money_is_zero(amount, self.currency):
                logger.warning(
                    "Transaction %s: %s refunded with no invoice to credit; the refund payment "
                    "stays open on the customer's account.", self.reference, amount,
                )
            return []

        credited = {}
        with elevate():
            for refund in await get_model("PaymentRefund").filter(
                transaction=self.id, state="Succeeded").prefetch_related("credit_notes").all():
                for note in refund.credit_notes or []:
                    credited[note.source_document] = credited.get(note.source_document, 0.0) + float(
                        note.total_amount
                    )
        open_ = []
        for invoice, applied in settled:
            room = round_money(applied - credited.get(invoice.number, 0.0), invoice.currency)
            if room > 0:
                open_.append((invoice, room))
        if not open_:
            return []

        CurrencyRate = get_model("CurrencyRate")
        total_room = sum(room for _invoice, room in open_)
        one_currency = len({invoice.currency_id for invoice, _room in open_}) == 1
        shares = []
        allocated = 0.0
        for index, (invoice, room) in enumerate(open_):
            in_invoice = amount
            if invoice.currency_id and self.currency_id and invoice.currency_id != self.currency_id:
                in_invoice = await CurrencyRate.convert(
                    amount, self.currency_id, invoice.currency_id, self.company_id, today
                )
            if final:
                share = room
            elif one_currency and index == len(open_) - 1:
                # The last takes what is left, so the shares add up to the refund exactly.
                share = in_invoice - allocated
            else:
                share = in_invoice * room / total_room
            share = round_money(min(share, room), invoice.currency)
            allocated += share
            if share > 0:
                shares.append((invoice, share))
        return shares

    async def _credit_note_lines(self, invoice, amount: float) -> list:
        """The lines of a credit note for `amount` of `invoice`, in its currency: each of the
        invoice's lines in proportion, on its own account and under its own taxes, so the
        tax taken back is the tax each line charged. Written as amounts (no product, a
        quantity of one): money is given back, not goods — no stock moves, no cost of sales
        is reversed and no order line reads as returned.

        The line amounts are rounded, so the note can land a cent or two off `amount`; the
        largest line absorbs that, and whatever its tax still makes unreachable is a tax-free
        rounding line, so the note equals the money that went back."""
        Tax = get_model("Tax")
        await invoice.fetch_related("lines", "lines__taxes", "currency")
        currency = invoice.currency
        total = float(invoice.total_amount)
        sources = [
            line for line in (invoice.lines or [])
            if line.display_type == "Product" and not money_is_zero(line.total, currency)
        ]
        if not sources or not total:
            return []
        ratio = amount / total
        priced = [
            round_money(line.quantity * line.unit_price * (1 - line.discount / 100.0) * ratio, currency)
            for line in sources
        ]

        async def line_totals():
            return [
                (await Tax.compute_line(list(line.taxes or []), 1.0, price, 0.0, currency=currency))["total"]
                for line, price in zip(sources, priced)
            ]

        totals = await line_totals()
        largest = max(range(len(sources)), key=lambda i: abs(totals[i]))
        for _attempt in range(3):
            difference = round_money(amount - sum(totals), currency)
            if money_is_zero(difference, currency) or not totals[largest]:
                break
            priced[largest] = round_money(priced[largest] + difference * priced[largest] / totals[largest], currency)
            totals = await line_totals()

        vals = []
        for sequence, (line, price) in enumerate(zip(sources, priced), start=1):
            if money_is_zero(price, currency):
                continue
            vals.append({
                "sequence": sequence,
                "display_type": "Product",
                "description": line.description,
                "quantity": 1.0,
                "unit_price": price,
                "account": line.account_id,
                "taxes": [["set", [tax.id for tax in line.taxes or []]]],
                "adjustment": line.adjustment,
            })
        difference = round_money(amount - sum(totals), currency)
        if not money_is_zero(difference, currency):
            vals.append({
                "sequence": len(sources) + 1,
                "display_type": "Product",
                "description": t("Rounding"),
                "quantity": 1.0,
                "unit_price": difference,
                "account": sources[largest].account_id,
                "taxes": [["set", []]],
            })
        return vals

    async def _post_refund_credit_note(self, invoice, amount: float):
        """Raise and post a credit note for `amount` of `invoice` (in its currency): the
        invoice's own header — customer, currency, terms, journal, fiscal details — with
        lines apportioned from its own (`_credit_note_lines`)."""
        Line = get_model("FinancialDocumentLine")
        note = await invoice.clone()
        await Line.filter(financial_document=note.id).delete()
        note.type = "Credit Note"
        note.date = await company_today(invoice.company_id)
        note.source_document = invoice.number
        # Why it is issued — stated where the country requires it (InvoiceRegime).
        note.credit_reason = t("Payment refunded ({reference})", reference=self.reference or invoice.number)
        await note.save()
        vals = await self._credit_note_lines(invoice, amount)
        for line_vals in vals:
            line_vals["financial_document"] = note.id
            line_vals["currency"] = invoice.currency_id
        if vals:
            await Line.create(vals)
        note = await get_model("FinancialDocument").filter(id=note.id).first()
        await note.post()
        return await get_model("FinancialDocument").filter(id=note.id).first()

    async def _apply_credit_note(self, note):
        """Set a refund's credit note against the invoice it reverses, through the one
        credit-application path."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await FinancialDocument.filter(
            company=note.company_id, type="Customer Invoice", number=note.source_document, state="Posted",
        ).first()
        if not invoice:
            return
        amount = min(float(invoice.total_due), float(note.total_due))
        if amount <= 0 or money_is_zero(amount, self.currency):
            return
        wizard = await get_model("ApplyCreditWizard").new({
            "target_document": invoice.id,
            "credit_document": note.id,
            "amount": amount,
            "currency": invoice.currency_id,
        })
        await wizard.action_confirm()

    async def _match_refund_to_payment(self, refund_payment, payment, amount: float, today):
        """Settle `amount` (in the payment's currency) of `refund_payment` against what
        `payment` still has unapplied: money received and returned close each other. Each is
        valued at its own rate, so a foreign payment returned at another rate realizes the
        difference, booked so both lines close."""
        Reconciliation = get_model("Reconciliation")
        for record in (refund_payment, payment):
            await record.fetch_related(
                "entry", "entry__lines", "entry__lines__account", "company", "company__currency",
            )
        step = (payment.company.currency.rounding if payment.company and payment.company.currency else None) or 0.01

        def control(record):
            return [
                line for line in (record.entry.lines if record.entry else []) or []
                if line.account and line.account.type in ("Receivable", "Payable")
            ]

        for refund_line in control(refund_payment):
            refund_side = refund_line.debit - refund_line.credit
            source = next((
                line for line in control(payment)
                if line.account_id == refund_line.account_id
                and (line.debit - line.credit) * refund_side < 0
                and abs(line.amount_residual) > step / 2
            ), None)
            if not source:
                continue
            source_value = round_float(amount * float(payment.exchange_rate or 1.0), rounding=step)
            refund_value = round_float(amount * float(refund_payment.exchange_rate or 1.0), rounding=step)
            match = min(source_value, refund_value, abs(refund_line.amount_residual), abs(source.amount_residual))
            debit, credit = (refund_line, source) if refund_side > 0 else (source, refund_line)
            settled = (await Reconciliation.create(
                debit_line=debit.id, credit_line=credit.id, amount=match, amount_currency=amount,
                currency=payment.currency_id, exchange_rate=1.0, date=today,
            ))[0]
            # Received at one rate and returned at another: what is left on either line is
            # the realized difference. A gain when less went out than came in.
            difference = round_float(source_value - refund_value, rounding=step)
            if abs(difference) > step / 2:
                fx_line = await Reconciliation.post_exchange_difference(
                    difference=difference,
                    is_inbound=payment.type == "Receive",
                    company_id=payment.company_id,
                    control_account_id=refund_line.account_id,
                    contact_id=payment.contact_id,
                    currency_id=payment.currency_id,
                    settlement_date=today,
                    label_reference=payment.number or self.reference,
                )
                stranded = source if abs(source_value) > abs(refund_value) else refund_line
                if fx_line.debit > 0:
                    pair = (fx_line, stranded)
                else:
                    pair = (stranded, fx_line)
                await Reconciliation.create(
                    debit_line=pair[0].id, credit_line=pair[1].id, amount=abs(difference),
                    amount_currency=0.0, currency=payment.currency_id, exchange_rate=1.0, date=today,
                )
                await Reconciliation.update([settled], exchange_entry=fx_line.entry_id)
            return

    async def _book_dispute_fee(self, fee: float):
        """Expense a chargeback's dispute fee (a gateway that reports chargebacks as refunds):
        Dr the fee account / Cr the payment's cash. In the transaction's currency, like the
        fee it is (it used to be posted as a raw company-currency number)."""
        company = await self._company()
        journal = await self._payment_journal(company)
        fee_account = await self._fee_account(company)
        cash_account = await self._cash_account(journal, company) if journal else None
        if not (journal and fee_account and cash_account):
            await self._booking_blocked(t(
                "A dispute fee could not be booked: there is no bank journal or bank charges "
                "account."))
            return
        with elevate():
            await self._post_entry(journal, company, f"Chargeback dispute fee - {self.reference}",
                                   [(fee_account, fee, None), (cash_account, -fee, None)])

    # =========================================================================
    # Disputes — money held back while the payer's bank decides
    # =========================================================================

    async def _apply_dispute(self, report: dict):
        """Book what the provider reports about a dispute of this payment.

        `report` is `{"reference", "amount", "fee", "status"}`; status is "Open" (the disputed
        money has left the account), "Won" (it came back) or "Lost" (it is gone). An inquiry
        that takes no money is not reported as a dispute at all. Each step books once:

        - Open: the money is owed back by the payer while the bank decides, so it moves from
          cash onto the customer's receivable (Dr receivable / Cr cash) and the dispute fee is
          expensed. The sale and its tax stand — the dispute may well be won.
        - Won: the money returns (Dr cash / Cr receivable).
        - Lost: it is written off (Dr write-off / Cr receivable).

        It used to be booked as a refund the moment it opened, with a credit note taking back
        the sale's revenue and tax, and nothing happened when the dispute was won."""
        PaymentDispute = get_model("PaymentDispute")
        reference = report.get("reference")
        status = report.get("status")
        if not reference or status not in ("Open", "Won", "Lost"):
            return
        with elevate():
            dispute = await PaymentDispute.filter(transaction=self.id, gateway_reference=reference).first()
            if dispute is None:
                if status != "Open":
                    # Closed before we saw the money go: nothing was booked, nothing to settle.
                    # A lost one still lost the money, so it is opened first.
                    if status == "Won":
                        return
                dispute = (await PaymentDispute.create(
                    transaction=self.id, gateway_reference=reference,
                    amount=float(report.get("amount") or 0.0), fee=float(report.get("fee") or 0.0),
                ))[0]
                await self._book_dispute_opening(dispute, report.get("fee_currency"))
            if status in ("Won", "Lost") and dispute.state == "Open":
                await self._book_dispute_outcome(dispute, status)

    async def _dispute_parts(self):
        """What a dispute books against: the company, the journal, the cash account, the
        customer and their receivable account."""
        company = await self._company()
        journal = await self._payment_journal(company)
        cash = await self._cash_account(journal, company) if journal else None
        await self.fetch_related("payment", "contact")
        contact = self.contact
        receivable = None
        if self.payment:
            await self.payment.fetch_related("contact", "entry", "entry__lines", "entry__lines__account")
            contact = self.payment.contact or contact
            receivable = next((
                line.account for line in (self.payment.entry.lines if self.payment.entry else []) or []
                if line.account and line.account.type == "Receivable"), None)
        if receivable is None:
            receivable = await get_model("Account").resolve_role(
                "accounts_receivable", company_id=company.id, required=False)
        return company, journal, cash, contact, receivable

    async def _book_dispute_opening(self, dispute, fee_currency=None):
        """The disputed money leaves cash for the customer's receivable; the fee, in the
        currency the provider charged it in (`fee_currency`, an ISO code), is expensed."""
        company, journal, cash, contact, receivable = await self._dispute_parts()
        if not (journal and cash and receivable):
            await self._booking_blocked(t(
                "A disputed payment could not be booked: there is no bank journal or "
                "receivable account."))
            return
        amount = float(dispute.amount)
        entry = await self._post_entry(journal, company, f"Disputed payment - {self.reference}",
                                       [(receivable, amount, contact), (cash, -amount, None)])
        await dispute.update(opening_entry=entry.id)
        fee = float(dispute.fee)
        if fee > 0:
            fee_account = await self._fee_account(company)
            currency = (await get_model("Currency").filter(name=fee_currency.upper()).first()
                        if fee_currency else None)
            if fee_account:
                await self._post_entry(journal, company, f"Chargeback dispute fee - {self.reference}",
                                       [(fee_account, fee, None), (cash, -fee, None)],
                                       currency_id=currency.id if currency else None)

    async def _book_dispute_outcome(self, dispute, outcome):
        company, journal, cash, contact, receivable = await self._dispute_parts()
        amount = float(dispute.amount)
        if outcome == "Won":
            other = cash
            label = f"Dispute won - {self.reference}"
        else:
            other = await get_model("Account").resolve_role(
                "write_off", company_id=company.id, required=False)
            label = f"Dispute lost - {self.reference}"
        if not (journal and other and receivable):
            await self._booking_blocked(t(
                "The dispute's outcome could not be booked: there is no bank journal, "
                "receivable or write-off account."))
            return
        entry = await self._post_entry(journal, company, label,
                                       [(other, amount, None), (receivable, -amount, contact)])
        await dispute.update(state=outcome, closing_entry=entry.id)
        await self._match_dispute_lines(dispute)

    async def _match_dispute_lines(self, dispute):
        """Close the receivable a dispute opened against the line that settled it."""
        Reconciliation = get_model("Reconciliation")
        await dispute.fetch_related("opening_entry", "opening_entry__lines", "opening_entry__lines__account",
                                    "closing_entry", "closing_entry__lines", "closing_entry__lines__account")
        if not (dispute.opening_entry and dispute.closing_entry):
            return
        opened = next((line for line in dispute.opening_entry.lines or []
                       if line.account and line.account.type == "Receivable" and line.debit > 0), None)
        closed = next((line for line in dispute.closing_entry.lines or []
                       if line.account and line.account.type == "Receivable" and line.credit > 0), None)
        if opened and closed and opened.account_id == closed.account_id:
            await Reconciliation.create(
                debit_line=opened.id, credit_line=closed.id, amount=min(opened.debit, closed.credit),
                amount_currency=float(dispute.amount), currency=self.currency_id, exchange_rate=1.0,
                date=await company_today(dispute.company_id),
            )

    # =========================================================================
    # Refunds reported one by one — booked once each, reversed if they fail
    # =========================================================================

    async def _apply_reported_refund(self, report: dict):
        """Book one refund the provider reports — `{"reference", "amount", "status"}` — once.

        Succeeded (or still pending: the money is committed) and not booked yet → booked. A
        refund booked earlier with no reference (reported only as a running total) and the
        same amount is that refund: it takes the reference instead of being booked again —
        a refund made in the provider's dashboard used to be booked from the total and then
        again from its own event. Failed or cancelled after being booked → reversed."""
        PaymentRefund = get_model("PaymentRefund")
        reference = report.get("reference")
        amount = float(report.get("amount") or 0.0)
        status = (report.get("status") or "succeeded").lower()
        if not reference:
            return
        with elevate():
            booked = await PaymentRefund.filter(transaction=self.id, gateway_reference=reference).first()
            if status in ("failed", "canceled", "cancelled"):
                if booked and booked.state != "Failed":
                    await self._reverse_refund(booked)
                return
            if booked or amount <= 0:
                return
            if await self._adopt_unreferenced_refund(reference, amount):
                return
        await self._record_refund(amount, gateway_reference=reference)

    async def _adopt_unreferenced_refund(self, reference, amount) -> bool:
        """A refund booked with no provider id (known then only as a total) that matches
        `amount` gets `reference`. Returns whether one did."""
        await self.fetch_related("currency")
        with elevate():
            for refund in await get_model("PaymentRefund").filter(
                transaction=self.id, gateway_reference__isnull=True, state="Succeeded",
            ).order_by("id ASC").all():
                if money_is_zero(float(refund.amount) - amount, self.currency):
                    await refund.update(gateway_reference=reference)
                    return True
        return False

    async def _reverse_refund(self, refund):
        """A refund the provider reports as failed: the money did not go back. Its outgoing
        payment and credit notes are cancelled, it stops counting toward what was refunded,
        and the transaction reads Captured again (or Partially Refunded if others stand)."""
        await refund.fetch_related("payment", "credit_notes")
        with elevate():
            if refund.payment and refund.payment.state != "Cancelled":
                await refund.payment.cancel()
            for note in refund.credit_notes or []:
                if note.state == "Posted":
                    await note.cancel()
            await refund.update(state="Failed")
            standing = await get_model("PaymentRefund").filter(
                transaction=self.id, state="Succeeded").count()
            await self.with_ctx(refund_reversal=True).update(
                state="Partially Refunded" if standing else "Captured")

    async def book_refund_job(self, amount: float, gateway_reference: str = None):
        """Book a refund the provider has already paid out, when booking it at the time failed
        — a background job, so the money that went back is in the books even then."""
        txn = await type(self).filter(id=self.id).first()
        if txn is None:
            return
        await txn._lock_row()
        if gateway_reference:
            await txn._apply_reported_refund(
                {"reference": gateway_reference, "amount": amount, "status": "succeeded"})
        else:
            await txn._record_refund(amount)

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

    async def action_open_refund(self):
        """Ask how much to give back — all that is left, or part of it."""
        if self.state not in REFUNDABLE_STATES:
            raise UserError(t("Only a captured payment can be refunded."))
        return {
            "type": "wizard",
            "model": "RefundPaymentWizard",
            "title": t("Refund Payment"),
            "ctx": {"default_transaction": self.id},
        }

    async def action_refund(self, amount: float = None):
        """Give `amount` back to the payer through the provider — by default all that has not
        been refunded yet — and book it (`_record_refund`). Any number of refunds can follow
        one another up to the amount captured."""
        await self._lock_row()
        if self.state not in REFUNDABLE_STATES:
            raise UserError(t("Only a captured payment can be refunded."))
        await self.fetch_related("currency")
        remaining = await self.refundable_amount()
        amount = remaining if amount is None else round_money(float(amount), self.currency)
        if amount <= 0 or money_is_zero(amount, self.currency) or (
            amount > remaining and not money_is_zero(amount - remaining, self.currency)
        ):
            raise UserError(t(
                "A refund must be more than nothing and no more than the {remaining} not refunded yet.",
                remaining=format_monetary(remaining, self.currency, locale=await ambient_number_locale()),
            ))

        # Through the company's payment connection, elevated: whoever may refund a payment
        # need not be able to read the integration (its credentials included). Fetched as
        # them, the relation came back unread for every such role and the refund crashed.
        with elevate():
            integration = await self._scoped_integration()
            result = await integration.refund_transaction(self, amount) or {}
        if not result.get("success"):
            raise UserError(result.get("error_message") or t("The payment provider refused the refund."))

        # The provider has paid it out: from here it must reach the books. A booking that fails
        # (a locked period, a missing account) is retried as a job instead of rolling the
        # refund's record back while the money is already gone.
        try:
            async with savepoint():
                await self._record_refund(amount, gateway_reference=result.get("refund_reference"))
        except Exception as exc:
            logger.exception("Refund of %s was paid out but could not be booked", self.reference)
            await enqueue(self.book_refund_job, amount, result.get("refund_reference"),
                          key=f"book-refund:{self.id}:{result.get('refund_reference') or amount}",
                          attempts=5)
            return {
                "type": "notify",
                "color": "orange",
                "message": t("{amount} went back to the payer, but could not be booked yet ({error}). "
                             "It is booked automatically once that is fixed.",
                             amount=format_monetary(amount, self.currency, locale=await ambient_number_locale()),
                             error=str(exc) or t("an unexpected error")),
            }
        return {
            "type": "notify",
            "color": "green",
            "message": t("{amount} refunded.", amount=format_monetary(
                amount, self.currency, locale=await ambient_number_locale())),
        }

    # =========================================================================
    # Payment holds — authorise now, capture or release later
    # =========================================================================

    async def _scoped_integration(self):
        """This transaction's gateway, with its credentials read for the transaction's OWN
        company. Credentials are `company_scoped` and the work that captures, releases or
        re-checks a payment (a cron, an operation runner, a webhook) runs with no company
        selected, so a plain read resolves them to the empty global default."""
        await self.fetch_related("integration")
        integration = self.integration
        if integration and self.company_id:
            with as_company(self.company_id):
                scoped = await get_model("Integration").filter(
                    id=integration.id).bypass_cache().first()
            if scoped:
                integration = scoped
        return integration

    async def capture(self, amount: float = None):
        """Take the money this hold reserved: all of it, or `amount` of it (the rest is released
        by the gateway). The capture is the payment — the Payment is posted against the
        transaction's document, as for any card payment. Returns the transaction.

        Idempotent: a capture already recorded is not repeated, and the gateway is asked with a
        key that makes a retry after a timeout return the first answer.

        The gateway's answer decides the state: captured → Captured; the hold is gone (released,
        or lapsed) → Cancelled; refused for another reason → still Authorized, with the reason in
        `error_message`. A call that never got an answer RAISES, with the hold untouched: the
        money may have moved, so nothing may conclude otherwise."""
        from fullfinity.engine.environment import is_live

        if self.state == "Captured":
            return self
        if self.state != "Authorized" or not self.manual_capture:
            raise UserError(t("Only a payment held on the card can be captured."))
        await self.fetch_related("currency")
        held = float(self.amount)
        step = (self.currency.rounding if self.currency else None) or 0.01
        amount = held if amount is None else round_money(float(amount), self.currency)
        if amount <= 0 or compare(amount, held, rounding=step) > 0:
            raise UserError(t("A capture must be more than nothing and no more than the amount held."))

        # Capturing is the consequence of what the hold paid for starting — a server going live,
        # an order shipping — and whoever caused that need hold no payment rights.
        with elevate():
            integration = await self._scoped_integration()
            if not await is_live():
                # A copy of the database never reaches the real gateway.
                result = {"status": "captured", "gateway_reference": self.gateway_reference}
            else:
                result = await integration.capture_authorization(self, amount)
            status = (result or {}).get("status")
            if status == "captured":
                if compare(amount, held, rounding=step) < 0:
                    # A partial capture: the payment is what was taken, not what was held.
                    self.amount = amount
                    await self.save()
                await self.process_gateway_response(
                    status="captured", gateway_reference=result.get("gateway_reference"),
                    fees=result.get("fee"), raw_response={"source": "capture", "amount": amount},
                )
            elif status == "cancelled":
                await self.process_gateway_response(
                    status="cancelled",
                    error_message=result.get("error_message") or t("The hold had already been released."),
                    raw_response={"source": "capture"},
                )
            else:
                self.error_message = (result or {}).get("error_message") or t(
                    "The payment provider refused the capture.")
                await self.save()
        return self

    async def void(self):
        """Release this hold: nothing is taken, and the customer's bank frees the amount.
        Returns the transaction — Cancelled once the gateway confirms, else still Authorized with
        the reason in `error_message`.

        Never raises for the gateway's sake: a release that did not go through is retried by
        `cron_release_expiring_holds` before the hold could lapse, and costs the customer
        nothing meanwhile, so whatever asked for it (a server being torn down) carries on."""
        from fullfinity.engine.environment import is_live

        if self.state == "Cancelled":
            return self
        if self.state != "Authorized" or not self.manual_capture:
            raise UserError(t("Only a payment held on the card can be released."))
        with elevate():
            integration = await self._scoped_integration()
            try:
                if not await is_live():
                    result = {"status": "cancelled"}
                else:
                    result = await integration.void_authorization(self)
            except Exception as exc:
                logger.exception("Transaction %s: the hold could not be released", self.reference)
                result = {"status": "failed", "error_message": str(exc)}
            status = (result or {}).get("status")
            if status == "cancelled":
                await self.process_gateway_response(
                    status="cancelled", raw_response={"source": "void"})
            elif status == "captured":
                # Captured meanwhile (by another path, or at the provider): the money was taken,
                # and the payment is recorded rather than lost.
                await self.process_gateway_response(
                    status="captured", gateway_reference=result.get("gateway_reference"),
                    raw_response={"source": "void"})
            else:
                self.error_message = (result or {}).get("error_message") or t(
                    "The payment provider refused to release the hold.")
                await self.save()
        return self

    async def cron_release_expiring_holds(cls):
        """Release every hold that nothing captured and that is about to lapse.

        A card issuer drops an uncaptured authorisation on its own after about a week, without a
        word to us. Released here a day before, the customer's money is freed on our say, the
        transaction records that it was, and whatever was waiting to capture it learns the hold
        is gone (and charges the saved card instead, if it still has to). One job per hold
        (`release_hold_job`); returns how many it queued."""
        due = await cls.filter(
            state="Authorized", manual_capture=True,
            authorized_until__lte=utc_now() + HOLD_RELEASE_MARGIN,
        ).order_by("id ASC").all()
        waiting = await queued_job_keys([_job_key(txn) for txn in due])
        queued = 0
        for txn in due:
            if _job_key(txn) not in waiting:
                # One job per hold, keyed on the transaction: releasing it is a call to the
                # gateway, and one hold's failure must not undo another's release.
                await enqueue(txn.release_hold_job, key=_job_key(txn), attempts=3)
                queued += 1
        return queued

    async def release_hold_job(self):
        """Release this hold if nothing captured it meanwhile — a background job."""
        if self.state != "Authorized":
            return
        await self.void()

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

        Each stale transaction is its own background job (`reconcile_job`), keyed on it: a
        status call to a slow gateway holds up no other, and one transaction's posting is never
        undone by another's error. Returns how many it queued.
        """
        from datetime import timedelta

        cutoff = utc_now() - timedelta(minutes=cls._RECONCILE_AFTER_MINUTES)
        stale = await cls.filter(
            state__in=["Pending", "Settling"], initiated_at__lt=cutoff, integration__isnull=False,
        ).order_by("id ASC").all()
        waiting = await queued_job_keys([_job_key(txn) for txn in stale])
        queued = 0
        for txn in stale:
            if _job_key(txn) not in waiting:
                await enqueue(txn.reconcile_job, key=_job_key(txn), attempts=1)
                queued += 1
        return queued

    async def reconcile_job(self):
        """Ask the gateway what happened to this transaction, and apply it — a background job.
        Safe to run twice: a transaction no longer Pending or Settling is left alone, and
        `process_gateway_response` is idempotent."""
        cls = type(self)
        txn = await cls.filter(id=self.id).prefetch_related("integration").first()
        if txn is None or txn.state not in ("Pending", "Settling") or not txn.integration:
            return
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
            # Raised: the job ends Failed with the reason, and the next sweep asks again.
            raise UserError(t("{reference} could not be checked with its payment provider: {error}",
                              reference=txn.reference, error=str(e) or t("it gave no reason"))) from e

        status = (result or {}).get("status")
        if status in (None, "unknown"):
            logger.warning(
                "Reconciliation sweep: %s is still unresolved and its provider cannot "
                "report a status. Check it at the gateway.",
                txn.reference,
            )
            return

        # "pending"/"settling" for something already in that state is the normal
        # answer for a debit still in flight — nothing to do, and not a problem.
        target = cls._RECONCILE_STATE_FOR.get(status)
        if not target or target == txn.state:
            return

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
        logger.info(
            "Reconciliation sweep: %s resolved to %s (no return/webhook had arrived).",
            txn.reference,
            status,
        )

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
