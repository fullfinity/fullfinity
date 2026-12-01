# SPDX-License-Identifier: Apache-2.0
"""Paying for a quote online.

This lives in the bridge rather than in `sales` because paying a quote needs BOTH apps:
`sales` owns the order, `online_payment` owns `Integration.get_payment_integrations()`,
`quote_payment_methods()` and `PaymentTransaction`. Neither app depends on the other, so
either one hosting this code has to reach across a dependency it does not declare — which is
exactly what happened before: `sales` declared `can_pay_online` and guarded its compute with a
registry probe for `Integration`. That probe was wrong (the *method* comes from
`online_payment`, the *model* from `integrations`), so any install with integrations but
without online_payment — a shipping-carrier or bank-feed install — passed the guard and then
raised `AttributeError` on the next line.

With the code here there is nothing to probe: the bridge only installs when both apps are
present, so every model and method it calls is guaranteed to exist.

Gateway-agnostic by construction — it depends on `online_payment` alone and never names a
provider. Whichever gateways are installed (`payment_stripe`, `payment_adyen`, …, each of
which extends `Integration`) are discovered at runtime through `get_payment_integrations()`.
"""

from fullfinity.engine.base import *
from fullfinity.engine.exceptions import UserError


class SaleOrderSaleOnlinePayment(Model):
    """Online-payment surface on a sales order."""

    __inherit__ = "SaleOrder"

    can_pay_online = Boolean(
        description="Can Pay Online",
        calculate="compute_can_pay_online",
        store=False,
    )

    # Per-quote opt-out. A gateway being live is a property of the *business*, not of any
    # one deal — but plenty of individual deals settle on account, by bank transfer, or on
    # credit terms, and a card button on those is wrong. Defaults on, so nothing changes
    # for a business that wants online payment everywhere, and the additive migration
    # backfills existing quotes to True.
    allow_online_payment = Boolean(
        default=True,
        description="Offer Online Payment",
        hint="Let this customer pay this quote by card or wallet in the portal. Turn it off "
        "for a deal that settles on account or by bank transfer — the customer can still "
        "accept and sign it online.",
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("state", "allow_online_payment")
    async def compute_can_pay_online(self):
        """True when this quote is payable, the company offers online payment, and at least
        one payment integration is live.

        Three independent conditions, each of which can legitimately say no: the document's
        own stage, the company's decision to offer it at all, and this one deal's opt-out.
        """
        for record in self:
            if record.state not in ("Quote", "Sent") or not await record._online_payment_offered():
                record.can_pay_online = False
                continue
            integrations = await get_model("Integration").get_payment_integrations()
            record.can_pay_online = len(integrations) > 0

    async def _online_payment_offered(self) -> bool:
        """Does this order offer paying online at all? The one answer, read by the computed
        flag (the button) and by `_assert_online_payment_offered` (the enforcement).

        "Online Payment on Quotes" is a decision about QUOTATIONS — whether a trade quote
        carries a pay-now button. A webshop order is not a quotation: paying is how a
        shopper places it, so the setting must not reach the shop's checkout. It used to:
        switching card payment off on quotes also made every webshop checkout fail with
        "Online payment is not available for this quote". A webshop order still honours
        its own per-order opt-out.
        """
        if not self.allow_online_payment:
            return False
        if self.origin == "Ecommerce":
            return True
        return bool(
            await get_model("Configuration").get_config("offer_online_payment_on_quotes", self.company_id)
        )

    async def _assert_online_payment_offered(self):
        """Refuse a payment the quote does not offer.

        The portal exposes `action_pay_online`/`action_accept_and_pay` in its
        `allowed_actions`, so a customer can POST to them directly. Hiding the button is
        presentation; this is the enforcement.
        """
        if not await self._online_payment_offered():
            raise UserError(t("Online payment is not available for this quote."))

    # =========================================================================
    # PORTAL ACTIONS
    # =========================================================================

    async def action_pay_online(self, amount: float = None):
        """
        Portal action: Initiate online payment for a quote.

        Only available in Quote state. Amount is editable but capped at order total.

        Args:
            amount: Payment amount (defaults to order total, max is order total)
        """
        if self.state not in ("Quote", "Sent"):
            raise UserError("Online payment is only available for quotes (Quote state).")
        # The model refuses an expired quote itself; hiding the button is not a check.
        if self.is_expired:
            raise UserError(t("This quote has expired. Ask for an updated quote."))

        await self._assert_online_payment_offered()

        await self.fetch_related("currency", "company", "contact")

        # Determine payment amount (default to total, cap at total)
        max_amount = float(self.total)
        if amount is None:
            amount = max_amount
        else:
            amount = float(amount)
            if amount <= 0:
                raise UserError("Payment amount must be greater than zero.")
            if amount > max_amount:
                raise UserError(t("Payment amount cannot exceed the order total ({max_amount}).", max_amount=max_amount))

        Integration = get_model("Integration")

        # Selection over (gateway × method), each with its own surcharge/discount quote —
        # same contract as invoices, so a quote/ecommerce payment shows and charges the
        # right per-method total. ACH-only-USD gating is handled inside the quote.
        currency_name = self.currency.name if self.currency else ""
        quotes = await Integration.quote_payment_methods(amount, currency_name)
        if not quotes:
            raise UserError("No payment methods are configured. Please contact support.")

        # A single method → nothing to choose; initiate directly.
        if len(quotes) == 1:
            q = quotes[0]
            integrations = await Integration.get_payment_integrations()
            integration = next((i for i in integrations if i.id == q["integration_id"]), None)
            return await self._initiate_payment_with_integration(
                integration, amount, method_type=q["method_type"]
            )

        # Legacy flat list kept for the picker fallback (no surcharge) until the UI fully
        # consumes `methods`.
        seen, integration_list = set(), []
        for q in quotes:
            if q["integration_id"] not in seen:
                seen.add(q["integration_id"])
                integration_list.append(
                    {"id": q["integration_id"], "name": q["display_name"], "display_name": q["display_name"]}
                )

        return {
            "type": "payment_selection",
            "methods": quotes,
            "integrations": integration_list,
            "amount": amount,
            "max_amount": max_amount,
            "currency": currency_name,
            "document_id": self.id,
            "document_model": "SaleOrder",
            "editable_amount": True,
        }

    async def start_payment_checkout(self, amount: float = None):
        """Record a payment attempt for this order and return the checkout page to send
        the buyer to. Always a URL, whatever the gateways are and however many.

        This is the ecommerce entry point. A shop cannot present a picker of its own and
        then a gateway's form as well — it tried, took the first method silently, and had
        no branch for a gateway that isn't a redirect. Choosing happens on the checkout
        page now, beside the form the choice produces.
        """
        if self.state not in ("Quote", "Sent"):
            raise UserError("This order can no longer be paid online.")

        await self._assert_online_payment_offered()
        await self.fetch_related("currency", "company", "contact")

        amount = float(amount if amount is not None else (self.total))
        if amount <= 0:
            raise UserError("Payment amount must be greater than zero.")

        Integration = get_model("Integration")
        currency_name = self.currency.name if self.currency else ""
        quotes = await Integration.quote_payment_methods(amount, currency_name)
        if not quotes:
            raise UserError("No payment methods are configured. Please contact support.")

        integrations = await Integration.get_payment_integrations()
        first = next((i for i in integrations if i.id == quotes[0]["integration_id"]), None)

        # One quote is not a choice — charge it. Several, and the payer picks on the page.
        if len(quotes) == 1:
            return await self._initiate_payment_with_integration(
                first, amount, method_type=quotes[0]["method_type"]
            )
        return await self._initiate_payment_with_integration(
            first, amount, payer_chooses_method=True
        )

    async def _initiate_payment_with_integration(
        self,
        integration,
        amount: float,
        signature_data: dict = None,
        method_type: str = None,
        payer_chooses_method: bool = False,
    ):
        """
        Initiate payment with a specific integration (and chosen method).
        Creates transaction, folds in the method surcharge/discount, returns redirect URL.

        Args:
            integration: The payment integration to use
            amount: Payment amount
            signature_data: Optional signature data to store for post-payment confirmation
            method_type: The chosen payment method (folds its surcharge/discount + locks it)
            payer_chooses_method: Nobody has chosen for this payer — the checkout page
                offers them the (gateway × method) quotes first. `integration` is then
                only a starting point, replaced by whatever they pick.
        """
        PaymentTransaction = get_model("PaymentTransaction")

        await self.fetch_related("company", "currency", "contact")

        # Prepare pending action data (for post-payment order confirmation)
        pending_action_data = None
        if signature_data:
            pending_action_data = {"signature_data": signature_data}

        # Create transaction with return_path for post-payment redirect
        # PaymentTransaction is owned by online_payment; the acting role (a backend
        # invoicing/sales user hitting the Pay-Online button, or a portal/ecommerce visitor)
        # has no online_payment ACL. Initiating the payment is the authorized action; the
        # transaction it creates is a trusted side-effect, so elevate the create. (The portal
        # and ecommerce callers already elevate — this is redundant-safe there.)
        with elevate():
            transaction = await PaymentTransaction.create(
                integration=integration.id,
                document_model="SaleOrder",
                document_id=self.id,
                amount=amount,
                currency=self.currency.id if self.currency else None,
                contact=self.contact.id if self.contact else None,
                company=self.company.id if self.company else None,
                pending_action_data=pending_action_data,
                payer_chooses_method=payer_chooses_method,
                # Ecommerce carts return to the shop's thankyou page; portal/quote
                # payments return to the portal document — the page the payer came from,
                # which for a customer who opened the emailed link is that link (set by the
                # portal's token route), not the signed-in page they cannot open.
                return_path=(
                    f"/shop/checkout/thankyou/{self.id}"
                    if self.origin == "Ecommerce"
                    else self.ctx.get("portal_return_path") or f"/portal/quotes/{self.id}"
                ),
            )

        # Fold the chosen method's surcharge/discount into the charged amount (elevated,
        # like the create above — the acting role has no online_payment ACL).
        if method_type:
            with elevate():
                await transaction.apply_method_charge(method_type)

        base_url = await get_app_config("base_url", self.company.id if self.company else None) or ""

        # Hand over to the checkout page rather than starting the gateway here. It presents
        # whatever the gateway asks for — hosted hand-off, embedded form, QR — so this path
        # no longer has to be a redirect. It used to return the gateway's session verbatim
        # and every caller had to cope: the shop's checkout said "Unable to start payment"
        # for an embedded gateway, and the portal button quietly did nothing.
        return {"type": "url", "url": transaction[0].checkout_url(base_url)}

    async def action_accept_and_pay(self, amount: float = None):
        """
        Portal action: Accept (sign) the quote AND initiate payment in one step.

        This is called from the portal signature modal. The flow is:
        1. Validate the order can be confirmed (Quote state, has lines)
        2. Initiate payment (order stays in Quote)
        3. Order is confirmed ONLY when payment succeeds (via webhook/return)

        This prevents orders from being confirmed when payment is cancelled.

        Deferring acceptance is why the portal must keep a plain Accept & Sign path beside
        this button: a customer who signs here and then declines to pay has still accepted,
        and the portal replays their signature against `action_confirm` rather than dropping
        the signed intent.

        Returns redirect URL to payment gateway.
        """
        # Validate the order CAN be confirmed (but don't confirm yet)
        if self.state not in ("Quote", "Sent"):
            raise UserError("Only quotes can be accepted.")
        # An expired quote's prices no longer stand; accepting it is refused here, not only
        # by the portal hiding the button.
        if self.is_expired:
            raise UserError(t("This quote has expired. Ask for an updated quote."))

        # Accepting is still fine on a quote that doesn't take card — that is what plain
        # Accept & Sign is for. It's the *pay* half of this action that has to be refused.
        await self._assert_online_payment_offered()

        await self.fetch_related("lines")
        if not self.lines:
            raise UserError("Cannot accept a quote without lines.")

        # Check credit limit before proceeding
        await self._check_credit_limit()

        await self.fetch_related("currency", "company", "contact")

        # Capture signature data (saved by portal route before calling this method)
        # This will be stored in the transaction and applied when payment succeeds
        signature_data = {
            "signature": self.signature,
            "signed_by": self.signed_by,
        }

        # Determine payment amount (default to total, cap at total)
        max_amount = float(self.total)
        if amount is None:
            amount = max_amount
        else:
            amount = float(amount)
            if amount <= 0:
                raise UserError("Payment amount must be greater than zero.")
            if amount > max_amount:
                raise UserError(t("Payment amount cannot exceed the order total ({max_amount}).", max_amount=max_amount))

        # Selection over (gateway × method), each with its own surcharge/discount quote —
        # same contract as invoices and action_pay_online. No payment method configured at
        # all → confirm the order immediately (legacy fallback).
        Integration = get_model("Integration")

        currency_name = self.currency.name if self.currency else ""
        quotes = await Integration.quote_payment_methods(amount, currency_name)
        if not quotes:
            await self.action_confirm()
            return {
                "type": "notify",
                "color": "green",
                "message": "Order confirmed successfully.",
            }

        # A single method → initiate directly (still applies its surcharge + confirms on success).
        if len(quotes) == 1:
            q = quotes[0]
            integrations = await Integration.get_payment_integrations()
            integration = next((i for i in integrations if i.id == q["integration_id"]), None)
            return await self._initiate_payment_with_integration(
                integration, amount, signature_data=signature_data, method_type=q["method_type"]
            )

        seen, integration_list = set(), []
        for q in quotes:
            if q["integration_id"] not in seen:
                seen.add(q["integration_id"])
                integration_list.append(
                    {"id": q["integration_id"], "name": q["display_name"], "display_name": q["display_name"]}
                )

        return {
            "type": "payment_selection",
            "methods": quotes,
            "integrations": integration_list,
            "amount": amount,
            "max_amount": max_amount,
            "currency": currency_name,
            "document_id": self.id,
            "document_model": "SaleOrder",
            "editable_amount": True,
            "signature_data": signature_data,  # Pass to frontend for later use
        }
