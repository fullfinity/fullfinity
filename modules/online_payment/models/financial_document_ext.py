# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action

# The documents a customer pays us on. A credit note is money we owe the customer, and a
# debit note is the vendor side (a supplier's refund of a bill), so neither is collected
# through a payment page. The form's `visible` rules name the same type.
ONLINE_PAYABLE_TYPES = ("Customer Invoice",)

class FinancialDocumentOnlinePayment(Model):
    """
    Extends FinancialDocument with online payment capabilities.
    Adds payment link creation and transaction viewing.
    """

    __inherit__ = "FinancialDocument"

    # `invoicing` freezes a Posted document down to its terms and its state. That freeze is
    # right — the numbers are in the books — but it would make this switch unusable, because
    # the pay button only exists on a Posted invoice: the one moment you might want to turn
    # it off is the one moment the record is locked.
    #
    # A SEPARATE rule rather than an override of invoicing's: exclusions from every matching
    # rule are unioned, so this exempts one more field and leaves the rest of the freeze
    # exactly as invoicing declared it — including anything invoicing adds later. Re-stating
    # its rule under its own id would silently drop that.
    #
    # Safe to leave editable on a posted document: it decides whether a button is offered,
    # touches no amount, no journal entry and no transaction already in flight.
    _controlled_edits = [{
        "rows": False,
        "id": "financial_document_online_payment",
        "condition": "Q(state__in=['Posted', 'Cancelled'])",
        "exclusions": ["allow_online_payment"],
    }]

    # Computed fields for online payment status
    has_payment_link = Boolean(
        description="Has Payment Link",
        calculate="compute_online_payment_fields",
        store=False,
    )
    active_payment_link_count = Integer(
        description="Active Payment Links",
        aggregate=Count("payment_links", filter=Q(state="Active")),
        store=False,
    )
    online_payment_url = Char(url=True,
        max_length=500,
        description="Online Payment URL",
        calculate="compute_online_payment_fields",
        store=False,
    )
    pending_online_payment = Boolean(
        description="Has Pending Online Payment",
        calculate="compute_online_payment_fields",
        store=False,
    )
    online_transaction_count = Integer(
        description="Online Transactions",
        aggregate=Count("online_transactions"),
        store=False,
    )
    can_pay_online = Boolean(
        description="Can Pay Online",
        calculate="compute_can_pay_online",
        store=False,
    )

    # Per-document opt-out. A gateway being live is a property of the *business*, not of
    # any one bill — but plenty of invoices settle on account, by bank transfer, or on
    # credit terms already agreed, and a card button on those is wrong (and, on a large
    # balance, expensive). Defaults on, so nothing changes for a business that wants
    # online payment everywhere, and the additive migration backfills existing invoices.
    allow_online_payment = Boolean(
        default=True,
        description="Offer Online Payment",
        hint="Let this customer pay this invoice by card or wallet in the portal. Turn it "
        "off for a bill that settles on account or by bank transfer — they can still view "
        "and download it online.",
    )

    @Model.calculate("payment_links", "payment_links__state", "online_transactions", "online_transactions__state")
    async def compute_online_payment_fields(self):
        """The link/transaction facts an aggregate cannot state on its own.

        The two COUNTS are `aggregate=Count(...)` on the fields themselves, resolved in one
        grouped query each. What is left needs the rows: a Boolean cannot be a Count, and
        the payment URL is built from a specific link. Both relations are loaded for the
        whole page up front, so this costs two queries for the page rather than four per
        record.
        """
        await self.fetch_related("company")
        for record in self:
            active_links = [l for l in (record.payment_links or []) if l.state == "Active"]
            record.has_payment_link = bool(active_links)

            if active_links:
                # Most recent active link — the same "id DESC, take one" as before.
                link = max(active_links, key=lambda l: l.id)
                base_url = await get_app_config("base_url", record.company.id if record.company else None) or ""
                record.online_payment_url = link.get_payment_url(base_url)
            else:
                record.online_payment_url = ""

            record.pending_online_payment = any(
                t.state in ("Draft", "Pending", "Authorized") for t in (record.online_transactions or [])
            )

    @Model.calculate("state", "payment_status", "type", "allow_online_payment")
    async def compute_can_pay_online(self):
        """Check if online payment is available for this invoice.

        Four independent conditions, each of which can legitimately say no: the document's
        own stage, its type, the company's decision to offer online payment at all, and
        this one invoice's opt-out.
        """
        Configuration = get_model("Configuration")
        for record in self:
            # Only posted, not fully paid customer invoices
            if record.state != "Posted":
                record.can_pay_online = False
                continue

            if record.payment_status == "Paid":
                record.can_pay_online = False
                continue

            if record.type not in ONLINE_PAYABLE_TYPES:
                record.can_pay_online = False
                continue

            if not record.allow_online_payment:
                record.can_pay_online = False
                continue

            if not await Configuration.get_config("offer_online_payment_on_invoices", record.company_id):
                record.can_pay_online = False
                continue

            # Check if payment integrations are available. `online_payment` depends on
            # `integrations` so the model is normally composed, but probe non-throwingly anyway —
            # a get_model() in a try/except logs a spurious "stale model cache" ERROR if absent.
            env = env_ctx.get()
            if "Integration" not in env.model_registry:
                record.can_pay_online = False
                continue
            integrations = await get_model("Integration").get_payment_integrations()
            record.can_pay_online = len(integrations) > 0

    async def action_create_payment_link(self):
        """
        Create a payment link for this document.
        Returns the link and optionally opens email composer.
        """
        if self.state != "Posted":
            raise UserError("Can only create payment links for posted documents.")

        if self.payment_status == "Paid":
            raise UserError("This document is already fully paid.")

        if self.type not in ONLINE_PAYABLE_TYPES:
            raise UserError("Payment links can only be created for customer invoices.")

        env = env_ctx.get()
        PaymentLink = get_model("PaymentLink")

        # Create the payment link
        link = await PaymentLink.create_for_document(
            self,
            amount=self.total_due,
            expires_days=30,
        )

        # Return action to view the link and optionally send email
        return {
            "type": "wizard",
            "model": "SendPaymentLinkWizard",
            "title": "Payment Link Created",
            "ctx": {
                "default_payment_link": link.id,
                "default_financial_document": self.id,
            },
        }

    async def action_collect_payment(self):
        """
        Open the Collect Payment wizard for online payment collection.
        Allows staff to initiate payment on behalf of customer.
        """
        if self.state != "Posted":
            raise UserError("Can only collect payments for posted documents.")

        if self.payment_status == "Paid":
            raise UserError("This document is already fully paid.")

        if self.type not in ONLINE_PAYABLE_TYPES:
            raise UserError("Online payments can only be collected for customer invoices.")

        return {
            "type": "wizard",
            "model": "CollectPaymentWizard",
            "title": "Collect Payment Online",
            "ctx": {
                "active_id": self.id,
                "default_document_id": self.id,
                "default_document_model": "FinancialDocument",
                "default_amount": self.total_due,
            },
        }

    async def action_view_online_transactions(self):
        """Open a view showing all online transactions for this document."""
        return await get_action(
            model="PaymentTransaction",
            global_filter=f"Q(financial_document__eq={self.id})",
        )

    async def action_view_payment_links(self):
        """Open a view showing all payment links for this document."""
        return await get_action(
            model="PaymentLink",
            global_filter=f"Q(financial_document__eq={self.id})",
        )

    # There is no "copy the payment link" action: `copy_to_clipboard` on a notify result is
    # read by nothing, so a button built on it would toast the URL and copy nothing.
    # Copying belongs to the link itself — the `Url` widget renders it as an anchor with its
    # own copy affordance (see the Send Payment Link wizard).

    async def _assert_online_payment_offered(self):
        """Refuse a payment the invoice does not offer.

        The portal exposes `action_pay_online` in its `allowed_actions`, so a customer can
        POST to it directly whether or not a button was drawn. Hiding the button is
        presentation; this is the enforcement.

        Deliberately NOT applied to a staff-issued payment link: creating and sending one
        is an explicit decision about this invoice, taken by someone who can see both
        switches, and the link carries its own token, expiry and audit trail.
        """
        if not self.allow_online_payment:
            raise UserError("Online payment is not available for this invoice.")
        Configuration = get_model("Configuration")
        if not await Configuration.get_config("offer_online_payment_on_invoices", self.company_id):
            raise UserError("Online payment is not available for this invoice.")

    async def action_pay_online(self):
        """
        Portal action: Initiate online payment.

        If only one payment integration is available, redirects directly to provider.
        If multiple integrations, returns data for frontend to show provider selection modal.
        """
        if self.state != "Posted":
            raise UserError("This invoice is not yet posted.")

        if self.payment_status == "Paid":
            raise UserError("This invoice is already paid.")

        await self._assert_online_payment_offered()

        env = env_ctx.get()
        Integration = get_model("Integration")

        await self.fetch_related("company", "currency")

        # The selection is over (gateway × method), each with its own surcharge/discount
        # quote — "Card — 103.00" and "Bank (ACH) — 100.00" from one gateway are distinct
        # choices. Availability is gated to what the enabled gateways actually offer.
        #
        # Elevated: the payer is a customer, entitled to pay THIS invoice (the portal opened
        # it under their record rules), not to read gateway configuration or write payment
        # transactions. Read as them, Pay Now answered every customer with a server error.
        currency_name = self.currency.name if self.currency else ""
        with elevate():
            quotes = await Integration.quote_payment_methods(float(self.total_due), currency_name)
        if not quotes:
            raise UserError("No payment methods are configured. Please contact support.")

        # A single method + no fee difference → nothing to choose; initiate directly.
        if len(quotes) == 1:
            q = quotes[0]
            with elevate():
                integrations = await Integration.get_payment_integrations()
                integration = next((i for i in integrations if i.id == q["integration_id"]), None)
                return await self._initiate_payment_with_integration(
                    integration, method_type=q["method_type"]
                )

        # `methods` is the new per-(gateway×method) quote surface (base/adjustment/total).
        # `integrations` is kept for the legacy provider-picker until the consolidated
        # island lands — it just lists gateways (no surcharge), so it keeps working.
        seen, integration_list = set(), []
        for q in quotes:
            if q["integration_id"] not in seen:
                seen.add(q["integration_id"])
                integration_list.append(
                    {"id": q["integration_id"], "name": q["display_name"], "display_name": q["display_name"]}
                )

        return {
            "type": "payment_selection",
            "methods": quotes,  # per (gateway × method): base_amount, adjustment, total
            "integrations": integration_list,  # legacy picker (no surcharge) — remove with consolidation
            "amount": float(self.total_due),
            "currency": currency_name,
            "document_id": self.id,
            "document_model": "FinancialDocument",
        }

    async def _initiate_payment_with_integration(self, integration, method_type=None):
        """
        Initiate payment with a specific integration (and chosen method).
        Creates transaction, folds in the method surcharge/discount, returns redirect URL.
        """
        env = env_ctx.get()
        PaymentTransaction = get_model("PaymentTransaction")

        await self.fetch_related("company", "currency", "contact")

        # Create transaction with return_path for post-payment redirect
        transaction = await PaymentTransaction.create(
            integration=integration.id,
            financial_document=self.id,
            document_model="FinancialDocument",
            document_id=self.id,
            amount=self.total_due,
            currency=self.currency.id if self.currency else None,
            contact=self.contact.id if self.contact else None,
            company=self.company.id if self.company else None,
            return_path=f"/portal/invoices/{self.id}",
        )

        # Fold the chosen method's surcharge/discount into the charged amount.
        if method_type:
            await transaction.apply_method_charge(method_type)

        base_url = await get_app_config("base_url", self.company.id if self.company else None) or ""

        # Hand over to the checkout page instead of starting the gateway here and asking
        # the caller to present whatever came back. Only a hosted redirect was ever really
        # handled: an embedded gateway returned its client config to a button that had no
        # idea what to do with it, so Pay Now did nothing at all and said nothing either.
        return {"type": "url", "url": transaction[0].checkout_url(base_url)}
