# SPDX-License-Identifier: Apache-2.0
import secrets

from fullfinity.engine.base import *
from fullfinity.engine.utils import round_money


# How long an opened card step may be completed; a gateway's hosted session is dead well before.
CARD_SETUP_TTL = 24 * 3600


def _sandbox_card(reference: str, declines: bool = False) -> dict:
    """A saved card as the sandbox gateway reports one — the shape a real gateway returns."""
    details = {"brand": "visa", "last4": "0002" if declines else "4242",
               "exp_month": 12, "exp_year": 2099}
    if declines:
        details["sandbox_declines"] = True
    return {"token_reference": reference, "payment_method_type": "card",
            "payment_method_details": details}

class PaymentIntegration(Model):
    """
    Extends Integration model with online payment capabilities.
    Payment provider modules (Stripe, PayPal, etc.) further extend this via __inherit__.
    """

    __inherit__ = "Integration"

    # Payment-specific fields on Integration (for payment integrations)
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
    is_sandbox = Boolean(
        default=False,
        description="Sandbox Test Gateway",
        hint="Built-in test provider: drives the full pay flow against an internal "
        "confirmation page and never contacts a real gateway or moves real money. "
        "Test mode only — for demos and development.",
    )
    # Where the gateway must send its events. A webhook secret was asked for on the form
    # while the address it signs was shown nowhere, so an admin could not finish the setup
    # without knowing the route. Derived, never typed: it is this record's own endpoint.
    payment_webhook_url = Char(
        description="Webhook URL",
        hint="Paste this address into your payment provider's webhook settings.",
        calculate="compute_payment_webhook_url",
        store=False,
    )
    payment_journal = ManyToOne(
        "Journal",
        related_name="payment_integrations",
        company_scoped=True,
        description="Payment Journal",
        on_delete="SET NULL",
        hint="Bank/Cash journal that captured payments from this provider post to "
        "(per company). Blank uses the company's bank or cash journal.",
        filter="Q(type__in=['Bank', 'Cash'])",
    )
    payment_fee_account = ManyToOne(
        "Account",
        related_name="payment_fee_integrations",
        company_scoped=True,
        description="Transaction Fee Account",
        on_delete="SET NULL",
        hint="Expense account the provider's transaction and dispute fees are booked to "
        "(per company). Blank uses the chart's bank charges account.",
        filter="Q(type__in=['Expense', 'Finance Cost'])",
    )

    # What the form's payment fields key their visibility on. A `visible:` rule is answered
    # in the browser, which cannot walk a to-many relation (`provides__code`), so the answer
    # `does_provide("payments")` gives is handed to it as a plain Boolean.
    is_payment_provider = Boolean(
        calculate="calc_is_payment_provider",
        store=False,
        description="Payment Provider",
        hint="Whether this integration takes payments (declared by its module).",
    )

    @Model.calculate()
    async def calc_is_payment_provider(self):
        await self.fetch_related("provides")
        for record in self:
            record.is_payment_provider = await record.does_provide("payments")

    @Model.calculate()
    async def calc_supports_test_mode(self):
        """Every gateway has a test environment, so the Mode / Sandbox URL controls
        (declared on `Integration`) apply to every payment provider."""
        await super().calc_supports_test_mode()
        await self.fetch_related("provides")
        for record in self:
            if await record.does_provide("payments"):
                record.supports_test_mode = True

    def get_payment_display_name(self) -> str:
        """Get display name for customers."""
        return self.payment_display_name or self.name or "Payment"

    async def payment_methods(self) -> list:
        """The payment-method *instruments* this integration offers the customer, each
        surcharged independently. Readable values (they flow to dispatch + config +
        frontend). Distinct from `payment_integration_type` (how the UI is presented:
        redirect/embedded/QR). Card is the default; "Bank Account (ACH)" is added when
        the provider supports it. Providers may override to add wallets/QR methods."""
        methods = ["Card"]
        if await self.supports_ach():
            methods.append("Bank Account (ACH)")
        return methods

    async def compute_surcharge(self, amount: float, method_type: str, currency=None) -> dict:
        """The fee-recovery adjustment for paying `amount` via `method_type`, for the
        company being billed. Returns {"amount", "rate", "label"} — a POSITIVE amount is a card
        surcharge, a NEGATIVE amount is a non-card discount (0 when no rule applies).

        The policy is company-level per method-type (the customer shouldn't pay a
        different fee based on which gateway routes it) and gated by what the gateways
        actually offer. Reads `PaymentMethodCharge` for the company being acted for
        (`env.company_id`) — it is a per-company row with a real `company` FK, not a
        `company_scoped` stored field."""
        env = env_ctx.get()
        # The company being acted for — NOT active_company_ids[0]. PaymentMethodCharge is a
        # real per-company row (an FK), so the switcher's arbitrarily-ordered selection could
        # surcharge a payer under a company that isn't the one being billed.
        company_id = env.company_id
        if not company_id and env.user:
            company = await get_user_company(env.user)
            company_id = company.id if company else None
        if not company_id:
            return {"amount": 0.0, "rate": 0.0, "label": None}

        Charge = get_model("PaymentMethodCharge")
        # Scoped to the company being charged: PaymentMethodCharge is company-scoped, and
        # `company_id` falls back to the user's own company, which is not necessarily among
        # the ticked ones. Unscoped, the rule read as absent and the caller silently applied
        # a ZERO surcharge — money quietly left on the table rather than an error.
        with as_company(company_id):
            rule = await Charge.filter(
                company=company_id, method_type=method_type, active=True
            ).first()
        if not rule:
            return {"amount": 0.0, "rate": 0.0, "label": None}
        if currency is None:  # the company's own, which the rule's fixed fee is stated in
            with elevate():
                company = await get_model("Company").filter(id=company_id).prefetch_related("currency").first()
            currency = company.currency if company else None
        return rule.adjustment_for(round_money(float(amount or 0), currency), currency)

    async def quote_payment_methods(cls, amount: float, currency_name: str = "") -> list:
        """Enumerate the payment *methods* a customer can choose from — one entry per
        (enabled provider × method) — each with its own surcharge/discount + total. This
        is the selection surface: e.g. "Card — 103.00" and "Bank Account (ACH) — 100.00"
        may both come from one Stripe integration, quoted differently."""
        integrations = await cls.get_payment_integrations(enabled_only=True)
        quotes = []
        # Every figure quoted is stated to the payment currency's own step.
        currency = (
            await get_model("Currency").filter(name=currency_name.upper()).include_archived().first()
            if currency_name else None
        )
        base = round_money(float(amount or 0), currency)
        is_usd = (currency_name or "").upper() == "USD"
        for integ in integrations:
            await integ.fetch_related("module")
            module_id = integ.module.identifier if integ.module else None
            for method in await integ.payment_methods():
                # ACH is a US-banking rail — USD only. Don't offer it for other currencies
                # (it would fail at charge time).
                if method == "Bank Account (ACH)" and not is_usd:
                    continue
                sc = await integ.compute_surcharge(base, method, currency)
                adjustment = round_money(float(sc.get("amount") or 0), currency)
                quotes.append(
                    {
                        "integration_id": integ.id,
                        "module_identifier": module_id,
                        "method_type": method,
                        "display_name": f"{integ.get_payment_display_name()} — {method}",
                        "integration_type": integ.payment_integration_type or "Redirect",
                        "base_amount": base,
                        "adjustment": adjustment,
                        "adjustment_label": sc.get("label"),
                        "total": round_money(base + adjustment, currency),
                        "currency": currency_name,
                    }
                )
        return quotes

    async def is_payment_enabled(self) -> bool:
        """Check if payment is enabled and integration is active."""
        if not await self.does_provide("payments"):
            return False
        return self.enabled

    # --- Payment methods to be overridden by specific integrations ---

    async def verify_webhook_signature(self, payload: bytes, signature: str, headers: dict = None) -> bool:
        """
        Verify webhook signature from payment gateway.
        Override in payment integration modules (narrow to your own records, `super()` for
        the rest).

        **Fails closed.** The webhook route is unauthenticated and runs elevated; an event it
        accepts moves money states. This used to return True, so any integration that did not
        override it — a new provider, a hand-made record, the sandbox gateway — accepted an
        unsigned POST as a genuine capture. A provider whose events are genuinely unsigned
        (Mollie's classic webhooks carry only an id) overrides this and re-reads the payment
        from the gateway instead of believing the body.

        Args:
            payload: Raw request body bytes
            signature: Primary signature header value
            headers: Full request headers dict (needed by some providers like PayPal)
        """
        return False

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
        if self.is_sandbox:
            return await self._create_sandbox_session(transaction)
        raise NotImplementedError(f"create_payment_session not implemented for {self.name}")

    async def _create_sandbox_session(self, transaction) -> dict:
        """Send the payer to the built-in sandbox checkout page (a redirect flow that
        mimics a hosted gateway). Test mode only: a sandbox provider has no real
        gateway behind it, so it must never process a Live payment — refuse loudly."""
        if self.integration_mode == "Live":
            raise UserError(
                "The sandbox test gateway cannot run in Live mode — it never makes a real charge."
            )
        # The integration is a shared record with no company; scope base_url to the
        # transaction's company.
        await transaction.fetch_related("company")
        company_id = transaction.company.id if transaction.company else None
        base_url = await get_app_config("base_url", company_id) or ""
        # The sandbox page stands in for a gateway's hosted page, and its buttons drive the
        # same /return and /cancel a real gateway does — so it carries the attempt's secret.
        return {
            "redirect_url": transaction.with_checkout_token(
                f"{base_url}/online_payment/sandbox/{transaction.reference}"
            )
        }

    async def process_webhook(self, event_type: str, payload: dict) -> dict:
        """
        Process webhook event from payment gateway.
        Override in payment integration modules.

        Returns:
            Dict with:
            - status: New status (pending/authorized/captured/failed/cancelled/refunded)
            - transaction_reference: Gateway reference
            - error_message: Optional error
            - on a refund (status "refunded"), how much went back — `refund_amount` and the
              provider's own `refund_reference` for one refund, or `refunded_total`, all
              that the payment has had refunded so far. With neither, the whole payment is
              taken to be refunded, so a provider that can say how much must.
        """
        raise NotImplementedError(f"process_webhook not implemented for {self.name}")

    async def process_return(self, request_data: dict, transaction=None) -> dict:
        """
        Handle return from redirect-based payment flow.
        Override in payment integration modules.

        `transaction` is the PaymentTransaction the customer is returning from. It is
        passed because a provider almost always needs its own `gateway_reference` to ask
        the gateway what actually happened, and without it the only options are trusting a
        query parameter the customer controls or returning "pending" and hoping a webhook
        arrives. Both were in the tree: providers that returned a bare "pending" here left
        every payment unconfirmed forever on an instance with no webhook endpoint set up.

        **A provider MUST NOT resolve the outcome from `request_data` alone.** Query
        parameters are attacker-supplied; verify against the gateway (or a signature the
        gateway computed) before reporting anything but "pending".
        """
        if self.is_sandbox:
            # The sandbox checkout page reports the tester's choice back through the
            # standard /return endpoint. "fail" simulates a declined payment; anything
            # else captures — exercising the real capture → payment → reconcile path.
            # The sandbox IS the gateway here, so what it "holds" is the attempt itself.
            if request_data.get("sandbox_result") == "fail":
                raise UserError("Sandbox: simulated payment failure.")
            if transaction is None:
                return {"status": "pending"}
            await transaction.fetch_related("currency")
            return {
                # A hold is authorised here and taken later by capture_authorization.
                "status": "authorized" if transaction.manual_capture else "captured",
                "gateway_reference": f"SANDBOX-{transaction.reference}",
                "amount": float(transaction.amount),
                "currency": transaction.currency.name if transaction.currency else "",
                "merchant_reference": transaction.reference,
            }
        return {"status": "pending"}

    async def resolve_return(self, request_data: dict, transaction) -> dict:
        """The payer's browser return, read through the provider and then VERIFIED.

        The one door every provider's return answer passes through: `process_return`
        extracts what the gateway holds (status, amount, currency, our reference, the
        object it read), and `PaymentTransaction.verify_gateway_result` decides whether that
        is this attempt's money — so no provider can forget the check. The stored
        `gateway_reference` is captured BEFORE the provider runs: it was written server-side
        when this attempt's session was created, which is what makes it a binding.
        """
        bound_reference = transaction.gateway_reference
        result = await self.process_return(request_data, transaction) or {}
        return await transaction.verify_gateway_result(result, bound_reference=bound_reference)

    async def webhook_endpoint_configured(self) -> bool:
        """Whether gateway-pushed events can actually reach us — a signing secret set, or a
        polling equivalent the provider drives itself. Override in providers that verify a
        webhook signature. Defaults to True so a provider that needs no webhook (or polls
        instead, as Authorize.Net does for eCheck) is not warned about."""
        return True

    async def enable_integration(self):
        result = await super().enable_integration()

        # Bank debit is the one rail whose outcome CANNOT arrive on the customer's return:
        # settlement and a bank return land days later with nobody on the page, so a
        # webhook is the proper channel for them. The sweep re-checks unresolved payments
        # as a backstop, but enabling bank debit with nowhere for events to land is worth
        # saying out loud rather than discovering when a returned debit is never reversed.
        if (
            await self.does_provide("payments")
            and await self.supports_ach()
            and not await self.webhook_endpoint_configured()
        ):
            return {
                "type": "notify",
                "title": t("Bank debit has no event channel"),
                "message": t(
                    "Bank payments settle — or are returned by the bank — days later, and "
                    "the provider reports that by webhook. Add the webhook signing secret "
                    "so a returned payment is reversed automatically. Until then payments "
                    "are only picked up by the periodic re-check."
                ),
                "color": "orange",
            }
        return result

    async def fetch_transaction_status(self, transaction) -> dict:
        """Ask the gateway for the authoritative current state of `transaction`.

        This is the safety net under every other confirmation path, swept periodically by
        `PaymentTransaction.cron_reconcile_pending`. A customer's return happens once, at
        submission; a webhook may be unconfigured, misrouted, or simply late. Neither can
        be relied on alone, and the failure is silent in both directions:

        - card: money taken, no Payment posted, the order never confirmed;
        - **bank debit: worse.** Only the submission has a return. Settlement, a
          pre-settlement failure and a bank return (R01…) days later arrive by webhook and
          nothing else — so an unreversed bounce reads as cash received. That is why the
          sweep covers Settling as well as Pending, and why this method MUST be able to
          report a terminal-bad outcome, not just confirm successes.

        Return the same dict shape as `process_return`/`process_webhook`:
        `{"status": ..., "gateway_reference": ..., "payment_method_type": ..., "error_message": ...}`
        where status is one of pending / authorized / captured / settling / failed /
        cancelled / refunded / returned.

        The default returns `{"status": "unknown"}`, which the sweep treats as "this
        provider cannot be checked" and reports rather than silently skipping. Every
        gateway that ships is expected to implement it — pinned by
        `online_payment/tests/test_provider_seams.py`.
        """
        if self.is_sandbox:
            # The sandbox gateway holds no remote state — a submitted payment simply
            # completes, mirroring what its checkout page reports through `process_return`.
            return {
                "status": "authorized" if transaction and transaction.manual_capture else "captured",
                "gateway_reference": transaction.gateway_reference if transaction else None,
            }
        return {"status": "unknown"}

    async def refund_transaction(self, transaction, amount: float = None) -> dict:
        """
        Process refund for a transaction.
        Override in payment integration modules.

        A provider that cannot refund from here says so to the person who pressed Refund —
        it is a fact about their provider, not a defect to report with a traceback.
        """
        raise UserError(
            t("{provider} does not support refunds from Fullfinity. Refund the payment in "
              "your {provider} account.", provider=self.name)
        )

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

    async def supports_qr(self) -> bool:
        """Whether this provider can present a scan-to-pay QR (UPI / PIX / wallet) for
        in-person collection — POS shows it on the customer display. Override and return
        True in providers with a QR create_payment_session path. This is a POS capability
        INDEPENDENT of the web `payment_integration_type`, so one provider can do Checkout
        on the web AND QR at the POS from the same integration."""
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

    # --- Processing fees reported after the capture ---

    async def fee_reported_later(self) -> bool:
        """Whether this gateway can report a capture's processing fee after the fact, when it
        did not come with the capture (`fetch_transaction_fee`). Override and return True in
        gateways that can."""
        return False

    async def fetch_transaction_fee(self, transaction) -> dict | None:
        """The processing fee the provider charged on `transaction`'s capture:
        `{"fee": float, "currency": "USD" | None}` — the ISO code of the currency the fee is in,
        when it is not the transaction's — or None when it is not known (yet). Override in gateways that
        report fees after the capture."""
        return None

    # --- Tokenization (saved methods / off-session charging) ---

    async def supports_tokenization(self) -> bool:
        """Whether this gateway can save a payment method for later off-session
        charges. Override and return True in gateways that implement the hooks
        below. The built-in sandbox gateway saves simulated cards, so a subscription
        can be bought, renewed and dunned on a demo or test database with no real
        gateway behind it."""
        return bool(self.is_sandbox)

    async def save_token_from_transaction(self, transaction) -> dict:
        """After a successful payment, persist the payment method at the gateway
        for reuse and return its details.

        Override in tokenizing gateways. Return {} to indicate nothing was saved.

        Returns:
            {} or {"token_reference": str, "payment_method_type": str,
                   "payment_method_details": dict}
        """
        if self.is_sandbox and transaction.state in ("Captured", "Authorized"):
            return _sandbox_card(f"SANDBOX-CARD-{transaction.reference}")
        return {}

    async def charge_saved_token(self, transaction, token, amount: float) -> dict:
        """Charge a previously-saved token off-session (no customer interaction).
        Override in tokenizing gateways.

        Returns:
            {"status": "captured"/"failed", "gateway_reference": str,
             "error_message": str|None}
        """
        if self.is_sandbox:
            self._refuse_live_sandbox()
            # The card the tester chose to save on the sandbox page: one that pays, or one
            # that declines every later charge — the renewal that fails and goes to dunning.
            if (token.payment_method_details or {}).get("sandbox_declines"):
                return {"status": "failed", "gateway_reference": None,
                        "error_message": t("Your card was declined.")}
            return {"status": "captured",
                    "gateway_reference": f"SANDBOX-CHARGE-{transaction.reference}",
                    "error_message": None}
        raise NotImplementedError(f"Off-session charging is not supported by {self.name}.")

    # --- Payment holds: authorise now, capture or release later ---
    # A transaction with `manual_capture` set asks `create_payment_session` for an authorisation
    # only: the customer confirms the amount on the gateway's page (so their bank can ask them to
    # approve it), the return reports "authorized", and `PaymentTransaction.capture` / `void`
    # later take or release it through the two hooks below. Each provider that can hold answers
    # for its own records and passes the rest on with `super()`.

    async def supports_manual_capture(self) -> bool:
        """Whether this gateway can hold an amount on a card and take it later. Override and
        return True in providers that honour `transaction.manual_capture` and implement
        `capture_authorization` and `void_authorization`. The sandbox holds simulated cards."""
        return bool(self.is_sandbox)

    async def capture_authorization(self, transaction, amount: float) -> dict:
        """Take `amount` (at most what is held) of the authorisation `transaction` holds.

        Returns {"status": "captured" | "cancelled" | "failed", "gateway_reference": str|None,
        "fee": float|None, "error_message": str|None} — "cancelled" when the hold no longer
        exists (released, or lapsed). Raise only when the gateway gave no answer at all."""
        if self.is_sandbox:
            self._refuse_live_sandbox()
            return {"status": "captured", "gateway_reference": transaction.gateway_reference,
                    "error_message": None}
        raise UserError(t("{provider} cannot take a held payment from Fullfinity.",
                          provider=self.name))

    async def void_authorization(self, transaction) -> dict:
        """Release the authorisation `transaction` holds, taking nothing.

        Returns {"status": "cancelled" | "captured" | "failed", "error_message": str|None} —
        "captured" when it had already been taken."""
        if self.is_sandbox:
            self._refuse_live_sandbox()
            return {"status": "cancelled", "error_message": None}
        raise UserError(t("{provider} cannot release a held payment from Fullfinity.",
                          provider=self.name))

    # --- Save a method without a payment (setup / "update card") ---

    async def create_setup_session(self, contact, company, return_url: str, cancel_url: str = None,
                                   collect_billing_details: bool = False) -> dict:
        """Start a hosted flow to save a payment method WITHOUT charging — used
        by subscriptions to add or update a card off a payment. Override in
        tokenizing gateways.

        `collect_billing_details` asks the hosted page to require the payer's billing address
        (and, where the gateway can, their tax ID); `billing_details` reads them back. It is
        passed only when it is True, so an override written before it existed keeps working
        for every flow that does not ask.

        Returns:
            {} or {"redirect_url": str, "reference": str}
        """
        if self.is_sandbox:
            self._refuse_live_sandbox()
            # Where the sandbox page sends the tester back to is held here, against the
            # session, as a hosted gateway holds it — never read from the page's own URL.
            reference = f"SANDBOX-SETUP-{secrets.token_hex(12)}"
            await env_ctx.get().valstore("online_payment").set(
                f"sandbox_setup:{reference}",
                {"return_url": return_url, "cancel_url": cancel_url or return_url,
                 "contact": contact.id if contact else None, "result": None},
                ttl=CARD_SETUP_TTL)
            base_url = await get_app_config("base_url", company.id if company else None) or ""
            return {"redirect_url": f"{base_url}/online_payment/sandbox/setup/{reference}",
                    "reference": reference}
        return {}

    async def finalize_setup_session(self, session_reference: str, contact, company) -> dict:
        """After the customer completes a setup session, resolve the saved
        method and return its details so a PaymentToken can be created. Override
        in tokenizing gateways.

        Returns:
            {} or {"token_reference": str, "payment_method_type": str,
                   "payment_method_details": dict}
        """
        if self.is_sandbox:
            session = await env_ctx.get().valstore("online_payment").get(
                f"sandbox_setup:{session_reference}")
            if not session or session.get("result") not in ("saved", "saved_declining"):
                return {}
            return _sandbox_card(f"SANDBOX-CARD-{session_reference}",
                                 declines=session["result"] == "saved_declining")
        return {}

    async def billing_details(self, session_reference: str) -> dict:
        """The billing address and tax IDs the payer gave on the gateway's own page for the
        session `session_reference` (a setup session, or a payment session opened with
        `transaction.collect_billing_details`). Override in gateways that collect them.

        Returns {} when there is nothing, else::

            {"name": str|None, "line1": str|None, "line2": str|None, "city": str|None,
             "state": str|None,          # the gateway's region code ("CA", "NSW")
             "postal_code": str|None,
             "country": str|None,        # ISO 3166-1 alpha-2
             "tax_ids": [{"type": str, "value": str,     # the gateway's own type names
                          "verification": str|None}]}  # see `set_customer_tax_id`
        """
        return {}

    async def set_customer_tax_id(self, customer_reference, tax_id_type: str, value: str,
                                  contact=None, recheck_failed=True) -> dict:
        """Make `value` the tax ID of the gateway's customer `customer_reference`, and say what the
        gateway's own check of it found. Override in gateways that check tax IDs.

        - `customer_reference` is the gateway's customer id; with none, a customer is created for
          `contact` (its name and email) to hold the tax ID.
        - `tax_id_type` is the gateway's own type name ("eu_vat", "gb_vat").
        - Any other tax ID the customer holds is removed: a customer has one registration with us.
        - The same number already on the customer is left in place and its current result is
          returned, so asking again is how a pending check is read back. With `recheck_failed`
          (when the number was just given or saved), one whose check failed or could not be made
          is checked again; without it (reading back an earlier check) its result is returned as
          it stands — checking it again would replace a refusal with a new pending check every
          time it is read, so the refusal would never be seen.

        Returns {} when the gateway does not check tax IDs, else::

            {"customer": str,             # the customer holding it (created when none was given)
             "type": str, "value": str,
             "verification": "verified" | "unverified" | "pending" | "unavailable" | None}

        `pending` turns into one of the others a few seconds to minutes later; `unavailable` means
        the authority's service did not answer, and asking again checks the number again.
        """
        return {}

    def _refuse_live_sandbox(self):
        """The sandbox has no gateway behind it, so it must never stand in for a Live one."""
        if self.integration_mode == "Live":
            raise UserError(
                "The sandbox test gateway cannot run in Live mode — it never makes a real charge."
            )

    # --- The card step, bound to what it is for ---
    #
    # The return URL brings the setup-session reference back in the query string, where the
    # customer can swap in any other one: a session opened for a different contact, whose saved
    # card would then be billed for this purchase. So the session is bound server-side, when it is
    # opened, to what it is for (`purpose`, e.g. "subscription:42"); completing accepts only that
    # reference, once, and never adopts a stored method that belongs to another contact. Every
    # card-saving flow goes through these two — not create/finalize_setup_session directly.

    async def open_card_setup(self, purpose: str, contact, company, return_url: str,
                              cancel_url: str = None, collect_billing_details: bool = False) -> dict:
        """Start the gateway's save-a-method flow for `purpose` and remember its reference.

        `collect_billing_details` makes the gateway's page ask for the billing address (see
        `create_setup_session`); read it back with `billing_details(reference)`."""
        extra = {"collect_billing_details": True} if collect_billing_details else {}
        session = await self.create_setup_session(contact, company, return_url=return_url,
                                                  cancel_url=cancel_url, **extra)
        reference = (session or {}).get("reference")
        if reference:
            await env_ctx.get().valstore("online_payment").set(
                f"card_setup:{purpose}", reference, ttl=CARD_SETUP_TTL)
        return session or {}

    async def complete_card_setup(self, purpose: str, session_reference: str, contact, company):
        """The PaymentToken saved by the session opened for `purpose`, or None. Refuses any other
        reference, a second use of the same one, and a stored method owned by another contact."""
        store = env_ctx.get().valstore("online_payment")
        expected = await store.get(f"card_setup:{purpose}")
        if not expected or not session_reference or expected != session_reference:
            return None
        data = await self.finalize_setup_session(session_reference, contact, company)
        token_reference = data.get("token_reference") if data else None
        if not token_reference:
            return None
        PaymentToken = get_model("PaymentToken")
        token = await PaymentToken.filter(integration=self.id, token_reference=token_reference).first()
        if token and token.contact_id != contact.id:
            return None
        await store.delete(f"card_setup:{purpose}")  # single use
        if not token:
            token = (await PaymentToken.create(
                token_reference=token_reference, integration=self.id, contact=contact.id,
                company=company.id if company else None,
                payment_method_type=data.get("payment_method_type") or "card",
                payment_method_details=data.get("payment_method_details") or {},
                state="Active",
            ))[0]
        return token

    # --- ACH bank debit (delayed settlement) ---
    # A US bank-to-bank debit: the customer authorizes a mandate against a verified
    # bank account, the debit is *submitted* (not instantly captured), settles a few
    # business days later, and can be *returned* by the bank days after that (NSF,
    # closed account, unauthorized). The transaction lifecycle models this with the
    # Settling → Captured states and the Returned reversal; a provider implements the
    # hooks below. The mandate is stored as a PaymentToken (payment_method_type="ach").

    async def supports_ach(self) -> bool:
        """Whether this provider can collect US ACH bank debits. Override and return
        True in providers that implement the ACH hooks. The built-in sandbox gateway
        simulates the full ACH lifecycle for demos/tests."""
        return bool(self.is_sandbox)

    async def create_ach_session(self, transaction, verification_mode: str = "instant") -> dict:
        """Start collecting a bank-debit mandate — the customer links & authorizes a
        bank account. Mirrors `create_payment_session`: return a redirect/embedded
        handoff to the provider's hosted bank-link + authorization UI.

        Args:
            verification_mode: "instant" (provider-verified, e.g. bank login) or
                "micro_deposits" (two small deposits the customer later confirms).

        Returns:
            {"redirect_url": ...} or {"client_config": {...}}
        """
        if self.is_sandbox:
            return await self._create_sandbox_ach_session(transaction, verification_mode)
        raise NotImplementedError(f"ACH bank debit is not supported by {self.name}.")

    async def _create_sandbox_ach_session(self, transaction, verification_mode: str) -> dict:
        """Send the payer to the built-in sandbox bank-link page. Test mode only."""
        if self.integration_mode == "Live":
            raise UserError(
                "The sandbox test gateway cannot run in Live mode — it never makes a real debit."
            )
        await transaction.fetch_related("company")
        company_id = transaction.company.id if transaction.company else None
        base_url = await get_app_config("base_url", company_id) or ""
        mode = "micro_deposits" if verification_mode == "micro_deposits" else "instant"
        return {
            "redirect_url": transaction.with_checkout_token(
                f"{base_url}/online_payment/sandbox/ach/{transaction.reference}?mode={mode}"
            )
        }

    async def confirm_ach_mandate(self, transaction, request_data: dict) -> dict:
        """Finalize a bank-debit mandate after the customer returns from the hosted
        bank-link flow. Return the details to persist on the PaymentToken.

        Returns:
            {"token_reference": str, "mandate_reference": str|None,
             "verification_status": "Verified"|"Pending Verification",
             "payment_method_type": "ach",
             "payment_method_details": {"bank_name", "last4", "account_type"}}
            or {} if the mandate could not be established.
        """
        if self.is_sandbox:
            mode = (request_data or {}).get("mode", "instant")
            return {
                "token_reference": f"SANDBOX-ACH-{transaction.reference}",
                "mandate_reference": f"SANDBOX-MANDATE-{transaction.reference}",
                "verification_status": "Pending Verification"
                if mode == "micro_deposits"
                else "Verified",
                "payment_method_type": "ach",
                "payment_method_details": {
                    "bank_name": "Sandbox Bank",
                    "last4": "6789",
                    "account_type": "checking",
                },
            }
        raise NotImplementedError(f"ACH bank debit is not supported by {self.name}.")

    async def verify_ach_micro_deposits(self, token, amounts: list) -> dict:
        """Confirm a micro-deposit-verified mandate by checking the two deposit
        amounts (in cents) the customer entered. Override in providers that offer the
        micro-deposit path.

        Returns:
            {"verified": bool, "error_message": str|None}
        """
        if self.is_sandbox:
            # Sandbox: the magic amounts 0.32 / 0.45 verify; anything else fails.
            ok = sorted(int(a) for a in (amounts or [])) == [32, 45]
            return {"verified": ok, "error_message": None if ok else "Amounts do not match."}
        raise NotImplementedError(f"Micro-deposit verification is not supported by {self.name}.")

    async def charge_ach(self, transaction, token, amount: float) -> dict:
        """Submit an off-session ACH debit against a verified mandate. Unlike a card
        charge this does NOT settle synchronously — it returns "settling" and the
        provider later confirms settlement (or a return) by webhook.

        Returns:
            {"status": "settling"/"failed", "gateway_reference": str,
             "error_message": str|None}
        """
        if self.is_sandbox:
            return {
                "status": "settling",
                "gateway_reference": f"SANDBOX-ACHTXN-{transaction.reference}",
                "error_message": None,
            }
        raise NotImplementedError(f"ACH bank debit is not supported by {self.name}.")

    async def get_payment_integrations(cls, company_id: int = None, enabled_only: bool = True):
        """
        Get all payment integrations.

        Args:
            company_id: Optional company filter (not used currently as integrations are global)
            enabled_only: Only return enabled integrations

        Returns:
            List of Integration records that are payment providers
        """
        integrations = list(
            await get_model("Integration").providers("payments", enabled_only=enabled_only)
        )
        # Sort by payment_sequence
        integrations.sort(key=lambda x: x.payment_sequence or 10)

        return integrations

    @Model.calculate()
    async def compute_payment_webhook_url(self):
        base_url = (await get_app_config("base_url") or "").rstrip("/")
        for record in self:
            record.payment_webhook_url = f"{base_url}/payment/webhook/{record.id}" if record.id else ""
