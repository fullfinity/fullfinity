# SPDX-License-Identifier: Apache-2.0
"""
Online Payment Controller

Provides API endpoints for:
- Getting available payment integrations
- Initiating payments
- Checking transaction status
- Handling payment returns

Also provides payment link pages for customer self-service.
"""

import html
import logging
import os
from urllib.parse import quote, urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.base import (
    elevate,
    elevate_ctx,
    env_ctx,
    get_app_config,
    get_config,
    get_model,
    get_user_company,
    savepoint,
    t,
)
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.jinja_filters import ambient_number_locale, install_translation_global
from fullfinity.engine.template_compiler import currency_display_dict, format_monetary
from fullfinity.engine.exceptions import AccessError, FullfinityError, MissingError, UserError
from fullfinity.engine.utils import money_is_zero, round_money

logger = logging.getLogger(__name__)

_template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates")
_env = install_translation_global(
    Environment(loader=FileSystemLoader(_template_dir), autoescape=True)
)




class OnlinePaymentController(Controller):
    """
    Online Payment controller - extends 'web' to inherit theme support.
    """

    _name = "online_payment"
    __inherit__ = "web"

    def _get_redirect_url(self, transaction, status: str) -> str | None:
        """
        Build redirect URL from transaction's stored return_path.

        Args:
            transaction: PaymentTransaction with return_path set
            status: Payment status (success, failed, cancelled)

        Returns:
            Redirect URL or None if no return_path stored
        """
        # Re-checked on the way out, not only when stored: a row written before the check
        # existed may still hold `//elsewhere.example`, which a browser follows off-site.
        return_path = (
            get_model("PaymentTransaction").safe_return_path(transaction.return_path)
            if transaction
            else None
        )
        if not return_path:
            return None

        messages = {
            "success": (t("Payment Successful"), t("The payment was processed successfully."), "green"),
            "submitted": (
                t("Payment Submitted"),
                t("Your bank payment was submitted and is settling. This can take a few business days."),
                "blue",
            ),
            "failed": (t("Payment Failed"), t("The payment could not be processed."), "red"),
            "cancelled": (t("Payment Cancelled"), t("The payment was cancelled."), "orange"),
            "authorized": (
                t("Payment Authorised"),
                t("The amount is held on your card. Nothing is taken until it is due."),
                "green",
            ),
            "unverified": (
                t("Payment Not Confirmed"),
                t("We could not confirm this payment with the payment provider. If you were "
                "charged, please contact us."),
                "red",
            ),
            "pending": (
                t("Payment Pending"),
                t("We have not had confirmation from the payment provider yet. This page will "
                "update once it arrives."),
                "blue",
            ),
        }
        title, message, color = messages.get(status, (t("Payment"), t("Payment processed."), "blue"))
        notify = urlencode({"notify_title": title, "notify_message": message, "notify_color": color})

        separator = "&" if "?" in return_path else "?"
        return f"{return_path}{separator}{notify}"

    # =========================================================================
    # API Endpoints (for admin app and portal)
    # =========================================================================

    @route("/api/online_payment/integrations", methods=["GET"], auth="user")
    async def get_integrations(self, request: Request):
        """
        Get available payment integrations.

        Query params:
        - document_id: Optional document ID
        - model: Optional document model (default: FinancialDocument)
        """
        env = env_ctx.get()
        Integration = get_model("Integration")

        integrations = await Integration.get_payment_integrations()

        result = []
        for i in integrations:
            await i.fetch_related("module")
            result.append(
                {
                    "id": i.id,
                    "name": i.name,
                    "display_name": i.get_payment_display_name(),
                    "integration_type": i.payment_integration_type,
                    "module_identifier": i.module.identifier if i.module else None,
                }
            )

        return JSONResponse({"integrations": result})

    @route("/api/online_payment/initiate", methods=["POST"], auth="user")
    async def initiate_payment(self, request: Request):
        """
        Create a payment transaction and get integration instructions.

        JSON body:
        - integration_id: Payment integration ID
        - document_id: Document ID (invoice, sale order, etc.)
        - model: Document model (default: FinancialDocument)
        - amount: Payment amount
        - return_url: Optional URL to redirect after payment
        - cancel_url: Optional URL to redirect if cancelled
        - pending_action_data: Optional data for post-payment actions (e.g., signature_data)
        """
        data = await request.json()

        document_id = data.get("document_id")
        model = data.get("model", "FinancialDocument")
        if not document_id:
            raise UserError(t("A payment must be made against a document."))

        # The caller's own read: a portal user reaches only the documents their record rules
        # let them see, so this lookup is the access check for the document.
        DocumentModel = get_model(model)
        document = await DocumentModel.filter(id=document_id).first()
        if not document:
            raise MissingError(t("{model} not found.", model=model))
        # Authorised above; what starting the payment touches (the gateway's record, a new
        # payment transaction) a customer holds no rights on — so it runs elevated, exactly
        # as the emailed-link route below does once its token has named the document.
        with elevate():
            return await self._initiate_document_payment(model, document, data)

    @route("/portal/access/{token}/pay/initiate", methods=["POST"], auth="public")
    async def access_initiate_payment(self, request: Request, token: str):
        """Start a chosen payment method from the emailed document link (no login).

        The portal access token authorises exactly its one document, so the document comes
        from the token — never from the body — and is read elevated. Everything else (what
        may be paid, which methods are offered) is the same check as the signed-in route.
        """
        data = await request.json()
        with elevate():
            access = await get_model("PortalAccess").validate_token(token or "")
            if not access or not access.model or not access.record_id:
                raise AccessError(t("Invalid or expired access link."))
            document = await get_model(access.model).filter(id=access.record_id).first()
            if not document:
                raise MissingError(t("Document not found."))
            # Only the payment data travels in the body; the pending action may carry a
            # signature, never a different document.
            return await self._initiate_document_payment(access.model, document, data)

    async def _initiate_document_payment(self, model: str, document, data: dict):
        """Create the transaction for an already-authorised document and start it."""
        env = env_ctx.get()
        document_id = document.id
        integration_id = data.get("integration_id")
        amount = data.get("amount")
        method_type = data.get("method_type")
        # Client-supplied: kept only when it is a page on this site (see safe_return_path).
        return_path = get_model("PaymentTransaction").safe_return_path(data.get("return_path"))
        pending_action_data = data.get("pending_action_data")

        if not integration_id:
            raise UserError("Payment integration is required.")

        Integration = get_model("Integration")
        integration = await Integration.filter(id=integration_id).first()
        if not integration:
            raise MissingError("Payment integration not found.")

        if not await integration.is_payment_enabled():
            raise UserError("Payment integration is not enabled.")

        await document.fetch_related("currency", "contact", "company")

        # What may be paid is the document's to say, never the request's. An invoice is
        # paid in full — the portal offers no part-payment on one (that is what a payment
        # link with `allow_partial` is for) — so its amount IS the balance due. Anything else
        # (a sale order) may be paid in part, up to its total, as its own portal action
        # allows. The amount used to be taken from the body unchecked.
        if model == "FinancialDocument":
            await document._assert_online_payment_offered()
            if document.state != "Posted" or document.payment_status == "Paid":
                raise UserError(t("This invoice cannot be paid online."))
            ceiling = round_money(float(document.total_due), document.currency)
            amount = ceiling if amount in (None, "") else self._payment_parse_amount(amount, document.currency)
            if not money_is_zero(amount - ceiling, document.currency):
                raise UserError(t("An invoice is paid in full: {amount}.", amount=format_monetary(ceiling, document.currency, locale=await ambient_number_locale())))
        else:
            ceiling = round_money(float(document.total), document.currency)
            amount = ceiling if amount in (None, "") else self._payment_parse_amount(amount, document.currency)
            if amount > ceiling:
                raise UserError(t("Payment amount cannot exceed {amount}.", amount=format_monetary(ceiling, document.currency, locale=await ambient_number_locale())))
            # An order whose acceptance IS its payment (a webshop cart) is paid in full or
            # not at all — a part payment would otherwise start a checkout that, once
            # captured, cannot confirm it.
            if model == "SaleOrder":
                required = await document.amount_payment_must_cover()
                if required > 0 and not money_is_zero(amount - required, document.currency):
                    raise UserError(t("This order is paid in full: {amount}.", amount=format_monetary(required, document.currency, locale=await ambient_number_locale())))

        if amount <= 0:
            raise UserError("Invalid payment amount.")

        # Only a method the payer was actually offered — the same quotes the picker drew.
        currency_name = document.currency.name if document.currency else ""
        await self._payment_assert_offered(integration.id, method_type, amount, currency_name)

        company_id = document.company.id if document.company else None
        if not company_id:
            # User has no `company` field (its FK is `default_company`).
            company = await get_user_company(env.user)
            company_id = company.id if company else None

        # Create transaction
        PaymentTransaction = get_model("PaymentTransaction")
        transaction_data = {
            "integration": integration_id,
            "amount": amount,
            "company": company_id,
            "document_model": model,
            "document_id": document_id,
        }
        if model == "FinancialDocument":
            transaction_data["financial_document"] = document_id
        if document.currency:
            transaction_data["currency"] = document.currency.id
        if document.contact:
            transaction_data["contact"] = document.contact.id

        # Add pending action data (e.g., signature_data for SaleOrder confirmation)
        if pending_action_data:
            transaction_data["pending_action_data"] = pending_action_data

        # Store return path for post-payment redirect
        if return_path:
            transaction_data["return_path"] = return_path

        transaction = await PaymentTransaction.create(**transaction_data)

        # Fold the chosen method's surcharge/discount into the charged amount.
        if method_type:
            await transaction.apply_method_charge(method_type)

        # Build gateway return/cancel URLs (simple, no encoded state)
        base_url = await get_app_config("base_url", company_id) or ""
        return_url = f"{base_url}/api/online_payment/return"
        cancel_url = f"{base_url}/api/online_payment/cancel"

        # Initiate with integration
        result = await transaction.initiate_payment(
            return_url=return_url,
            cancel_url=cancel_url,
        )

        # The checkout page for this attempt, so a caller that cannot draw what the gateway
        # returned has somewhere to send the payer instead of a dead end. The portal modal
        # mounts redirects and embedded forms itself but has no QR surface, and told the
        # customer their method "could not be started" when a gateway offered one.
        # Deliberately NOT `checkout_url`: that key already means "the gateway's own hosted
        # page" in every provider's session, and every caller reads it as a redirect.
        result["checkout_page_url"] = transaction[0].checkout_url(base_url)
        # Where an embedded form sends the payer once the gateway confirms — the return
        # endpoint WITH this attempt's secret, which the browser cannot compose itself.
        result["return_url"] = transaction[0].return_url

        return JSONResponse(result)

    def _payment_parse_amount(self, value, currency) -> float:
        try:
            return round_money(float(value), currency)
        except (TypeError, ValueError):
            raise UserError("Invalid payment amount.")

    async def _payment_assert_offered(self, integration_id, method_type, amount, currency_name):
        """Refuse a (gateway, method) the payer was not offered.

        The picker lists `quote_payment_methods`; a request naming anything else — a method
        the gateway does not offer, a rail not available in this currency, a discount meant
        for another method — was accepted as long as the gateway was enabled.
        """
        Integration = get_model("Integration")
        quotes = await Integration.quote_payment_methods(amount, currency_name)
        try:
            integration_id = int(integration_id)
        except (TypeError, ValueError):
            raise UserError(t("That payment method is not available."))
        offered = any(
            q["integration_id"] == integration_id
            and (not method_type or q["method_type"] == method_type)
            for q in quotes
        )
        if not offered:
            raise UserError(t("That payment method is not available."))

    @route("/api/online_payment/transaction/{transaction_id}", methods=["GET"], auth="user")
    async def get_transaction(self, request: Request, transaction_id: int):
        """Get transaction status."""
        env = env_ctx.get()
        PaymentTransaction = get_model("PaymentTransaction")

        transaction = await PaymentTransaction.filter(id=transaction_id).first()
        if not transaction:
            raise MissingError("Transaction not found.")

        await transaction.fetch_related("integration", "currency")

        return JSONResponse(
            {
                "id": transaction.id,
                "reference": transaction.reference,
                "state": transaction.state,
                "amount": transaction.amount,
                "currency": transaction.currency.name if transaction.currency else None,
                "gateway_reference": transaction.gateway_reference,
                "error_message": transaction.error_message,
                "initiated_at": transaction.initiated_at.isoformat() if transaction.initiated_at else None,
                "completed_at": transaction.completed_at.isoformat() if transaction.completed_at else None,
            }
        )

    def _payment_plain_page(self, title: str, message: str, status_code: int = 200) -> HTMLResponse:
        """A bare result page. Both parts are ESCAPED: the message can carry a gateway's or
        an exception's text, which is not ours to put into markup."""
        return HTMLResponse(
            f"<h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>",
            status_code=status_code,
        )

    async def _payment_payer_transaction(self, params: dict):
        """The attempt a browser leg names, or None unless it also presents the attempt's
        secret. The reference (`txn=`) is printed on payment memos and exports; on its own it
        used to let anyone cancel or fail someone else's attempt — including a Captured one,
        which reversed its posted Payment."""
        txn_ref = params.get("txn") or params.get("reference")
        if not txn_ref:
            return None
        transaction = await get_model("PaymentTransaction").filter(reference=txn_ref).first()
        if not transaction or not transaction.checkout_token_matches(params.get("checkout_token")):
            return None
        return transaction

    def _payment_portal_fallback(self, transaction, title: str, message: str, color: str):
        """Redirect to the portal invoice the attempt's payment link was for, if any."""
        link = transaction.payment_link
        if link and link.financial_document_id:
            notify = urlencode({"notify_title": title, "notify_message": message, "notify_color": color})
            return RedirectResponse(url=f"/portal/invoices/{int(link.financial_document_id)}?{notify}")
        return None

    @route("/api/online_payment/return", methods=["GET"], auth="public")
    async def payment_return(self, request: Request):
        """
        Handle return from redirect-based payment integrations.
        Looks up transaction and processes the return.
        """
        # Public gateway callback: no logged-in user, authorized by the attempt's own
        # checkout token in the URL (put there when the session was created). Run as system
        # so the ACL-gated PaymentTransaction read/write (and the Payment it posts) succeed.
        elevate_ctx.set(True)
        params = dict(request.query_params)

        transaction = await self._payment_payer_transaction(params)
        if not transaction:
            # One answer for "no such attempt" and "wrong token", as on the checkout page.
            return self._payment_plain_page(
                t("Payment Error"), t("This payment link is not valid or has expired."), 404
            )
        txn_ref = transaction.reference

        await transaction.fetch_related("integration", "payment_link")

        # Ask the gateway what happened — and check that what it holds is THIS attempt's
        # money (resolve_return verifies amount, currency and binding). Only a failure HERE
        # means the payment could not be confirmed.
        try:
            result = await transaction.integration.resolve_return(params, transaction)
        except Exception as e:
            logger.warning("Transaction %s: return could not be confirmed: %s", txn_ref, e)
            # A browser leg can abandon an attempt still in flight, never undo a confirmed
            # one: record_payer_abandoned refuses anything past Pending.
            await transaction.record_payer_abandoned(
                status="failed", error_message=str(e), raw_response=params,
            )

            redirect_url = self._get_redirect_url(transaction, "failed")
            if redirect_url:
                return RedirectResponse(url=redirect_url)

            fallback = self._payment_portal_fallback(
                transaction, t("Payment Failed"), t("The payment could not be processed."), "red"
            )
            if fallback:
                return fallback

            return self._payment_plain_page(t("Payment Error"), str(e), 400)

        status = result.get("status")

        # Card captures immediately; an ACH selection returns "settling" (the debit
        # was submitted, funds are in-transit). Record either — the settling path
        # posts the payment to the in-transit account and marks the invoice paid,
        # optimistically; settlement/return then arrive by webhook.
        # A hold asked for (`manual_capture`) is recorded the same way once authorised: the
        # gateway confirmed the amount is held for this attempt, and the card it saved is stored
        # with it. Any other attempt's "authorized" is a capture still on its way, as before.
        holding = status == "authorized" and transaction.manual_capture
        if status in ("captured", "settling") or holding:
            # Recording a payment the gateway CONFIRMED. A failure here used to fall into the
            # handler above and overwrite the confirmed capture with Failed — reversing it,
            # and telling a customer whose money was taken that the payment failed, so they
            # paid again. Now the attempt is undone and the transaction stays as it was: the
            # gateway's webhook (or the reconciliation sweep) records it, and the customer is
            # told the payment is pending, which is true.
            try:
                async with savepoint():
                    await transaction.process_gateway_response(
                        status=status,
                        gateway_reference=result.get("gateway_reference"),
                        payment_method_type=result.get("payment_method_type"),
                        payment_method_details=result.get("payment_method_details"),
                        error_message=result.get("error_message"),
                        raw_response=params,
                        authorized_until=result.get("authorized_until"),
                    )
            except Exception:
                logger.exception(
                    "Transaction %s: could not record the %s the gateway confirmed; "
                    "left for the webhook or reconciliation", txn_ref, status)
                status = "pending"
        elif status in ("failed", "cancelled"):
            # The gateway's own answer, but reached through the payer's browser: it may end
            # an attempt still in flight, and must not reverse one already recorded — that
            # is the webhook's and the sweep's to do. A cancellation is recorded here as a
            # decline is: left to the webhook alone, a late event from before it could leave
            # the attempt Pending with nothing to put it right (fullfinity/fullfinity#453).
            if not await transaction.record_payer_abandoned(
                status=status, error_message=result.get("error_message"), raw_response=params,
            ):
                # Already recorded: the webhook got there first, and its answer stands.
                status = "cancelled" if transaction.state == "Cancelled" else "pending"

        # Report what actually happened. Every non-settling status used to read as
        # "success", so a declined card and a still-unconfirmed intent both sent the
        # customer back to a green "Payment Successful" banner over an unpaid document.
        outcome = {
            "captured": "success",
            "authorized": "authorized" if holding else "pending",
            "settling": "submitted",
            "failed": "failed",
            "cancelled": "cancelled",
            "unverified": "unverified",
        }.get(status, "pending")

        # Redirect back with the outcome status
        redirect_url = self._get_redirect_url(transaction, outcome)
        if redirect_url:
            return RedirectResponse(url=redirect_url)

        title, msg, color = {
            "authorized": (
                t("Payment Authorised"),
                t("The amount is held on your card. Nothing is taken until it is due."),
                "green",
            ),
            "submitted": (
                t("Payment Submitted"),
                t("Your bank payment was submitted and is settling. This can take a few business days."),
                "blue",
            ),
            "failed": (
                t("Payment Failed"),
                result.get("error_message") or t("The payment could not be processed."),
                "red",
            ),
            "cancelled": (
                t("Payment Cancelled"),
                t("The payment was cancelled. Nothing was charged."),
                "orange",
            ),
            "unverified": (
                t("Payment Not Confirmed"),
                t("We could not confirm this payment with the payment provider. If you were "
                "charged, please contact us."),
                "red",
            ),
            "pending": (
                t("Payment Pending"),
                t("We have not had confirmation from the payment provider yet."),
                "blue",
            ),
        }.get(
            outcome,
            (t("Payment Successful"), t("The payment was processed successfully."), "green"),
        )

        # Fallback: redirect to portal invoice page if payment link exists
        fallback = self._payment_portal_fallback(transaction, title, msg, color)
        if fallback:
            return fallback

        if outcome in ("failed", "unverified"):
            return self._payment_plain_page(t(title), msg, 400)
        if outcome == "cancelled":
            return self._payment_plain_page(t("Payment Cancelled"), t("Your payment was cancelled."))
        if outcome == "pending":
            return self._payment_plain_page(
                t("Payment Pending"),
                t("We have not had confirmation from the payment provider yet."),
            )
        if outcome == "authorized":
            return self._payment_plain_page(
                t("Payment Authorised"),
                t("The amount is held on your card. Nothing is taken until it is due."),
            )
        if outcome == "submitted":
            return self._payment_plain_page(
                t("Payment Submitted"),
                t("Your bank payment is settling — this can take a few business days."),
            )
        return self._payment_plain_page(t("Payment Successful"), t("Thank you for your payment!"))

    @route("/api/online_payment/cancel", methods=["GET"], auth="public")
    async def payment_cancel(self, request: Request):
        """Handle cancelled payments from redirect flow."""
        # Public gateway callback — run as system (see payment_return).
        elevate_ctx.set(True)
        params = dict(request.query_params)

        transaction = await self._payment_payer_transaction(params)
        if transaction:
            # Only an attempt still in flight: a payer clicking "back" must not cancel a
            # payment that was already captured, nor reverse a settling debit.
            await transaction.record_payer_abandoned(status="cancelled", raw_response=params)
            await transaction.fetch_related("payment_link")

            # Redirect back with cancelled status
            redirect_url = self._get_redirect_url(transaction, "cancelled")
            if redirect_url:
                return RedirectResponse(url=redirect_url)

            fallback = self._payment_portal_fallback(
                transaction, t("Payment Cancelled"), t("The payment was cancelled."), "orange"
            )
            if fallback:
                return fallback

        return self._payment_plain_page(t("Payment Cancelled"), t("Your payment was cancelled."))

    # =========================================================================
    # Checkout page — the one surface a payment is completed on
    # =========================================================================
    #
    # The page creates the gateway session on load and then draws whatever that gateway
    # asked for — it hands off to a hosted checkout, mounts the provider's embedded form,
    # or shows a QR code to scan. So a caller that wants a payment collected never branches
    # on presentation: it records the attempt and hands over `transaction.checkout_url()`.
    # That is what the Collect Payment wizard does for a staff member acting on a
    # customer's behalf, in place of the stub form it used to open, which had no card
    # field in it and asked the staff member to declare the outcome themselves.
    #
    # It is public because the payer is usually anonymous. Authorisation is the per-attempt
    # `checkout_token` in the URL, minted when the attempt is created by code that already
    # passed the document's own access checks.

    def _checkout_authorised(self, transaction, token: str) -> bool:
        """Constant-time check of the URL token against the attempt's own secret."""
        return transaction.checkout_token_matches(token)

    def _provider_mount_script(self, module_identifier: str) -> str | None:
        """URL of the gateway module's embedded-mount script, if it ships one.

        Convention: ``<module>/static/src/js/<gateway>_mount.js`` — the file that registers
        the gateway with the island's provider registry. Resolved across every module root
        so an enterprise or app-store gateway contributes exactly like a first-party one,
        and only emitted when it exists, so a gateway with no embedded UI costs no 404.
        """
        if not module_identifier:
            return None
        short = module_identifier.replace("payment_", "", 1)
        relative = os.path.join(module_identifier, "static", "src", "js", f"{short}_mount.js")
        # Wherever modules are installed from on THIS deployment — not a guess at the layout.
        from fullfinity.engine.module_registry import module_roots

        roots = module_roots()
        roots += [os.path.abspath(p) for p in (get_config("MODULE_PATHS", []) or [])]
        for root in roots:
            if os.path.isfile(os.path.join(root, relative)):
                return f"/{module_identifier}/static/src/js/{short}_mount.js"
        return None

    async def _checkout_props(self, transaction, integration, base_url: str) -> dict:
        """The parts of the page every mode shows: who is charging, for what, how much."""
        # A payer sent a link should be able to read the document before paying it — the
        # link's own token is what makes that page openable without an account.
        await transaction.fetch_related("payment_link")
        document_url = transaction.payment_link.get_document_url() if transaction.payment_link else ""

        return {
            "documentUrl": document_url,
            "reference": transaction.reference,
            "providerName": integration.get_payment_display_name() if integration else "",
            "amount": transaction.amount,
            "currency": transaction.currency.name if transaction.currency else "",
            "currencyFormat": currency_display_dict(transaction.currency) if transaction.currency else None,
            "documentLabel": transaction.financial_document.number
            if transaction.financial_document
            else "",
            "returnUrl": transaction.with_checkout_token(
                f"{base_url}/api/online_payment/return?txn={transaction.reference}"
            ),
            "cancelUrl": transaction.with_checkout_token(
                f"/api/online_payment/cancel?txn={transaction.reference}"
            ),
            "statusUrl": (
                f"/online_payment/checkout/{transaction.reference}/status"
                f"?token={transaction.checkout_token}"
            ),
        }

    async def _checkout_selection(self, transaction, base_url: str) -> dict | None:
        """Props for the method picker, or None when there is nothing to choose.

        A single quote is not a choice — pinning it silently keeps the payer one page
        closer to paying. When the attempt came from a payment link that allows a partial
        payment, the amount is theirs to set too, within the link's own floor and ceiling.
        """
        Integration = get_model("Integration")
        currency_name = transaction.currency.name if transaction.currency else ""
        base = round_money(float(transaction.amount) - float(transaction.payment_adjustment), transaction.currency)
        quotes = await Integration.quote_payment_methods(base, currency_name)

        if not quotes:
            raise UserError(t("No payment methods are available. Please contact us."))

        if len(quotes) == 1:
            await self._checkout_apply_choice(transaction, quotes[0]["integration_id"], quotes[0]["method_type"])
            return None

        props = await self._checkout_props(transaction, transaction.integration, base_url)
        props["mode"] = "select"
        props["methods"] = quotes
        # No gateway has been chosen yet. The attempt carries one only because a
        # transaction must reference something — naming it here titled the page "Stripe
        # Payments" over a list of four methods the payer hadn't picked from, which reads
        # as a decision already taken.
        props["providerName"] = ""
        props["selectUrl"] = (
            f"/online_payment/checkout/{transaction.reference}/select"
            f"?token={transaction.checkout_token}"
        )

        await transaction.fetch_related("payment_link")
        link = transaction.payment_link
        if link and link.allow_partial:
            props["editableAmount"] = True
            props["minimumAmount"] = float(link.minimum_amount)
            props["maximumAmount"] = base
        return props

    async def _checkout_apply_choice(self, transaction, integration_id: int, method_type: str, amount: float = None):
        """Point the attempt at the chosen gateway and method, re-quoting the surcharge."""
        Integration = get_model("Integration")
        integration = await Integration.filter(id=integration_id).first()
        if not integration or not await integration.is_payment_enabled():
            raise UserError(t("That payment method is not available."))

        values = {"integration": integration_id}
        if amount is not None:
            # Re-base: apply_method_charge folds the surcharge onto whatever amount stands.
            await transaction.fetch_related("currency")
            values["amount"] = round_money(float(amount), transaction.currency)
            values["payment_adjustment"] = 0.0
        await transaction.update(**values)
        await transaction.apply_method_charge(method_type)
        return transaction

    @route("/online_payment/checkout/{txn_ref}/select", methods=["POST"], auth="public")
    async def checkout_select(self, request: Request, txn_ref: str):
        """Record the payer's choice, then send them back to the page to pay."""
        elevate_ctx.set(True)
        PaymentTransaction = get_model("PaymentTransaction")
        transaction = await PaymentTransaction.filter(reference=txn_ref).first()

        if not transaction or not self._checkout_authorised(
            transaction, request.query_params.get("token") or ""
        ):
            return JSONResponse({"error": "Not found"}, status_code=404)

        if transaction.state != "Draft":
            return JSONResponse({"error": "This payment has already been started."}, status_code=400)

        body = await request.json()
        amount = body.get("amount")

        if amount is not None:
            await transaction.fetch_related("payment_link")
            link = transaction.payment_link
            await transaction.fetch_related("currency")
            ceiling = round_money(float(transaction.amount) - float(transaction.payment_adjustment), transaction.currency)
            floor = float(link.minimum_amount) if link else 0.0
            # The payer types this, so the bounds are re-checked here and not merely in the
            # form: a partial-payment link is a permission to pay LESS, not to pay anything.
            if not link or not link.allow_partial:
                amount = None
            elif float(amount) <= 0 or float(amount) > ceiling or float(amount) < floor:
                return JSONResponse(
                    {"error": t("Enter an amount between {floor} and {ceiling}.", floor=floor, ceiling=ceiling)},
                    status_code=400,
                )

        # Only what the picker offered for this attempt — the same quotes it drew. A request
        # naming another (gateway, method) used to be applied as long as the gateway was
        # enabled: a discount meant for one rail on another, or a test gateway the page
        # never listed.
        await transaction.fetch_related("currency")
        currency_name = transaction.currency.name if transaction.currency else ""
        quoted_on = float(amount) if amount is not None else round_money(
            float(transaction.amount) - float(transaction.payment_adjustment), transaction.currency
        )
        try:
            await self._payment_assert_offered(
                body.get("integration_id"), body.get("method_type"), quoted_on, currency_name
            )
        except UserError as e:
            return JSONResponse({"error": str(e)}, status_code=400)

        await self._checkout_apply_choice(
            transaction, body.get("integration_id"), body.get("method_type"), amount
        )

        base_url = await get_app_config("base_url", transaction.company_id) or ""
        return JSONResponse({"url": transaction.checkout_url(base_url)})

    async def _checkout_shell(self, request: Request, path: str, name: str):
        """Public shell for the checkout page — same theme every other public page gets."""
        self._current_request = request
        self._preview_mode = False
        self._draft_settings = None
        self._preview_theme_module_id = None
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result, None, None
        page = self._create_dynamic_page(name, meta_description=t("Complete your payment."), seo_noindex=True)
        request_context = await self._get_request_context(request, path)
        render_context = await self._build_render_context(page, [], request_context)
        return page, request_context, render_context

    async def _checkout_render(self, request, page, request_context, render_context, **extra):
        render_context.setdefault("error", None)
        render_context.setdefault("props", None)
        render_context.setdefault("mount_script", None)
        render_context.update(extra)
        content = _env.get_template("payment_checkout.jinja").render(**render_context)
        html_content = await self._render_page(page, [content], render_context)
        return await self._build_response(request, html_content, request_context)

    @route(
        "/online_payment/checkout/{txn_ref}",
        methods=["GET"],
        auth="public",
        response_class=HTMLResponse,
    )
    async def checkout(self, request: Request, txn_ref: str):
        page, request_context, render_context = await self._checkout_shell(
            request, f"online_payment/checkout/{txn_ref}", t("Checkout")
        )
        if request_context is None:
            return page

        # Public page: the visitor is usually anonymous, so the transaction/integration
        # reads cannot require their model ACL. The URL token below is the access check.
        elevate_ctx.set(True)
        PaymentTransaction = get_model("PaymentTransaction")
        transaction = await PaymentTransaction.filter(reference=txn_ref).first()

        if not transaction or not self._checkout_authorised(
            transaction, request.query_params.get("token") or ""
        ):
            # One answer for "no such attempt" and "wrong token": a checkout page must not
            # confirm that a reference exists to someone who cannot open it.
            return await self._checkout_render(
                request, page, request_context, render_context,
                error=t("This payment link is not valid or has expired."),
            )

        await transaction.fetch_related("integration", "currency", "financial_document")
        integration = transaction.integration
        if not integration or not await integration.is_payment_enabled():
            return await self._checkout_render(
                request, page, request_context, render_context,
                error=t("This payment method is no longer available."),
            )

        # A resolved attempt is not re-payable — send the payer back where they started.
        if transaction.state not in ("Draft", "Pending"):
            outcome = {
                "Captured": "success",
                "Settling": "submitted",
                "Refunded": "success",
                "Failed": "failed",
                "Cancelled": "cancelled",
                "Returned": "failed",
            }.get(transaction.state, "pending")
            done = self._get_redirect_url(transaction, outcome)
            if done:
                return RedirectResponse(url=done)
            return await self._checkout_render(
                request, page, request_context, render_context,
                error=t("This payment has already been completed."),
            )

        base_url = await get_app_config("base_url", transaction.company_id) or ""

        # Reload, or a back-button return from a hosted checkout: the gateway session made
        # for this attempt cannot be handed out a second time (its client secret is not
        # ours to store), so the honest move is a fresh attempt, and this one is cancelled.
        if transaction.state == "Pending":
            transaction = await transaction.restart_attempt()
            return RedirectResponse(url=transaction.checkout_url(base_url))

        # Nothing has been decided for this payer yet — offer the methods before starting a
        # session. One picker, shared by every caller that doesn't choose for them (an
        # ecommerce order with several gateways, a payment link with none pinned), so the
        # per-method surcharge a customer is quoted is the one they are charged.
        if transaction.payer_chooses_method and not transaction.payment_method_type:
            selection = await self._checkout_selection(transaction, base_url)
            if selection is not None:
                return await self._checkout_render(
                    request, page, request_context, render_context, props=selection,
                )

        try:
            session = await transaction.initiate_payment(
                return_url=f"{base_url}/api/online_payment/return",
                cancel_url=f"{base_url}/api/online_payment/cancel",
            )
        except FullfinityError as e:
            # initiate_payment already recorded the failure on the transaction. These
            # messages are written for the person reading them, so show them.
            return await self._checkout_render(
                request, page, request_context, render_context, error=str(e),
            )
        except Exception:
            # A gateway/library failure. The payer gets a plain sentence — the detail is
            # on the transaction and in the log, not on a public page.
            logger.exception("Checkout: could not start a session for %s", transaction.reference)
            return await self._checkout_render(
                request, page, request_context, render_context,
                error=t("The payment provider could not be reached. Please try again."),
            )

        # Hosted checkout — hand the payer straight over. Keyed on what the gateway
        # actually returned, not on how the integration is configured: a gateway may
        # answer a request for an embedded form with a redirect (Stripe does exactly
        # that for ACH), and the payer must follow the session that was really created.
        redirect_url = session.get("redirect_url") or session.get("checkout_url")
        if redirect_url:
            return RedirectResponse(url=redirect_url)

        # The payer may have re-pointed the attempt at another gateway in the picker above.
        await transaction.fetch_related("integration")
        integration = transaction.integration
        await integration.fetch_related("module")
        module_identifier = integration.module.identifier if integration.module else None
        integration_type = session.get("integration_type") or "Redirect"

        props = await self._checkout_props(transaction, integration, base_url)
        props["moduleIdentifier"] = module_identifier

        if integration_type == "Embedded JS" and session.get("client_config"):
            props["mode"] = "embedded"
            props["config"] = session.get("client_config")
        elif integration_type == "QR Code" and (session.get("qr_image_url") or session.get("qr_data")):
            props["mode"] = "qr"
            props["qrImageUrl"] = session.get("qr_image_url")
            props["qrData"] = session.get("qr_data")
        else:
            # Neither a redirect, nor a form we can mount, nor a code to scan: there is no
            # way to pay here. Record it rather than showing an empty page over a
            # transaction that would sit Pending forever.
            await transaction.process_gateway_response(
                status="failed",
                error_message="The payment provider returned no way to complete the payment.",
            )
            return await self._checkout_render(
                request, page, request_context, render_context,
                error=t("This payment method could not be started. Please try another one."),
            )

        return await self._checkout_render(
            request, page, request_context, render_context,
            props=props,
            mount_script=self._provider_mount_script(module_identifier),
        )

    @route("/online_payment/pay/{link_code}", methods=["GET"], auth="public")
    async def pay_by_link(self, request: Request, link_code: str):
        """Open a payment link: record an attempt from the link's own terms, then pay.

        The link decides what the checkout page may offer — its amount (or a range, when
        it allows a partial payment) and its gateway, if one was pinned. Everything after
        that is the ordinary checkout page, so a link and a staff-collected payment run
        the same code from here on.
        """
        elevate_ctx.set(True)
        PaymentLink = get_model("PaymentLink")
        link = await PaymentLink.find_by_code(link_code, request.query_params.get("token") or "")

        page, request_context, render_context = await self._checkout_shell(
            request, f"online_payment/pay/{link_code}", t("Checkout")
        )
        if request_context is None:
            return page

        if not link:
            return await self._checkout_render(
                request, page, request_context, render_context,
                error=t("This payment link is not valid or has expired."),
            )

        is_valid, reason = await link.is_valid()
        if not is_valid:
            return await self._checkout_render(
                request, page, request_context, render_context, error=reason,
            )

        await link.fetch_related("financial_document", "currency", "contact", "company", "integration")

        # A link pinned to one gateway pays through that one; an unpinned link lets the
        # payer choose on the page. Either way the link is what decides, not the caller.
        integration = link.integration
        if not integration or not await integration.is_payment_enabled():
            Integration = get_model("Integration")
            available = await Integration.get_payment_integrations(enabled_only=True)
            if not available:
                return await self._checkout_render(
                    request, page, request_context, render_context,
                    error=t("No payment methods are available. Please contact us."),
                )
            integration = available[0]
            payer_chooses = True
        else:
            payer_chooses = False

        base_url = await get_app_config("base_url", link.company_id) or ""
        PaymentTransaction = get_model("PaymentTransaction")

        # Opening the link is a GET — mail scanners, link previews and a payer pressing
        # reload all open it — so it must not record a new attempt each time. An untouched
        # attempt from an earlier open (still Draft, nothing chosen, the link's own amount)
        # is the same attempt; hand that one out again. The GET cannot become a POST: the
        # link is what is mailed, and nothing else gets the payer to the checkout page.
        untouched = await PaymentTransaction.filter(
            payment_link=link.id,
            state="Draft",
            integration=integration.id,
            payer_chooses_method=payer_chooses,
            payment_method_type=None,
        ).order_by("id DESC").first()
        if untouched:
            await link.fetch_related("currency")
        if untouched and money_is_zero(float(untouched.amount) - float(link.amount), link.currency):
            await link.mark_accessed()
            return RedirectResponse(url=untouched.checkout_url(base_url))

        transaction = await PaymentTransaction.create(
            integration=integration.id,
            payment_link=link.id,
            financial_document=link.financial_document_id,
            document_model="FinancialDocument" if link.financial_document_id else link.document_model,
            document_id=link.financial_document_id or link.document_id,
            contact=link.contact_id,
            company=link.company_id,
            currency=link.currency_id,
            amount=link.amount,
            payer_chooses_method=payer_chooses,
            # Paid or abandoned, the customer lands back on the document they were sent.
            return_path=link.get_document_url(),
        )

        await link.mark_accessed()
        return RedirectResponse(url=transaction[0].checkout_url(base_url))

    @route("/online_payment/checkout/{txn_ref}/status", methods=["GET"], auth="public")
    async def checkout_status(self, request: Request, txn_ref: str):
        """Where the attempt stands — polled by the checkout page while a payer scans a QR
        code, since that flow is confirmed out-of-band by the gateway's webhook."""
        elevate_ctx.set(True)
        PaymentTransaction = get_model("PaymentTransaction")
        transaction = await PaymentTransaction.filter(reference=txn_ref).first()

        if not transaction or not self._checkout_authorised(
            transaction, request.query_params.get("token") or ""
        ):
            return JSONResponse({"error": "Not found"}, status_code=404)

        outcome = {
            "Captured": "success",
            "Settling": "submitted",
            "Failed": "failed",
            "Cancelled": "cancelled",
            "Returned": "failed",
        }.get(transaction.state)

        return JSONResponse(
            {
                "state": transaction.state,
                "settled": outcome is not None,
                "error_message": transaction.error_message,
                "redirect_url": self._get_redirect_url(transaction, outcome) if outcome else None,
            }
        )

    # =========================================================================
    # Sandbox test gateway — hosted-checkout stand-in (no real money moves)
    # =========================================================================

    @route("/online_payment/sandbox/{txn_ref}", methods=["GET"], auth="public")
    async def sandbox_checkout(self, request: Request, txn_ref: str):
        """Built-in sandbox 'hosted checkout' page.

        The sandbox integration's create_payment_session redirects the payer here.
        The tester picks an outcome; each button hits the SAME /return and /cancel
        endpoints a real redirect gateway would, so the full capture → payment →
        reconcile path runs for real. No gateway is contacted and no money moves.
        """
        # Public gateway page — run as system (see payment_return), on the attempt's secret.
        elevate_ctx.set(True)
        transaction = await self._payment_payer_transaction({**request.query_params, "txn": txn_ref})
        if not transaction:
            return self._payment_plain_page(t("Payment Error"), t("Transaction not found."), 404)

        await transaction.fetch_related("integration", "currency")
        integration = transaction.integration
        # Only the built-in sandbox provider is served here — never a real gateway.
        if not integration or not integration.is_sandbox:
            return self._payment_plain_page(t("Not Found"), "", 404)

        # Already-resolved transactions shouldn't be re-payable.
        if transaction.state not in ("Draft", "Pending"):
            done = self._get_redirect_url(transaction, "success") or "/portal"
            return RedirectResponse(url=done)

        code = transaction.currency.name if transaction.currency else ""
        number_format = await ambient_number_locale()
        amount = f"{format_monetary(transaction.amount, transaction.currency, locale=number_format)} {code}".strip()
        provider = integration.get_payment_display_name()

        ref = quote(transaction.reference, safe="")
        pay_url = transaction.with_checkout_token(f"/api/online_payment/return?txn={ref}&sandbox_result=success")
        fail_url = transaction.with_checkout_token(f"/api/online_payment/return?txn={ref}&sandbox_result=fail")
        cancel_url = transaction.with_checkout_token(f"/api/online_payment/cancel?txn={ref}")

        return HTMLResponse(self._render_sandbox_page(
            html.escape(provider), html.escape(amount), html.escape(pay_url, quote=True),
            html.escape(fail_url, quote=True), html.escape(cancel_url, quote=True),
            hold=transaction.manual_capture,
        ))

    def _render_sandbox_page(self, provider, amount, pay_url, fail_url, cancel_url,
                             hold=False) -> str:
        """Self-contained, theme-aware sandbox checkout page (no external assets)."""
        return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sandbox Checkout · {provider}</title>
<style>
  :root {{ color-scheme: light dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
         padding: 24px; font-family: Geist, ui-sans-serif, system-ui, -apple-system, sans-serif;
         background: #f5f5f5; color: #18181b; }}
  .card {{ width: 100%; max-width: 420px; background: #fff; border: 1px solid #e4e4e7; border-radius: 14px;
          padding: 28px; box-shadow: 0 8px 30px rgba(0,0,0,.06); }}
  .badge {{ display: inline-block; font-size: 11px; font-weight: 600; letter-spacing: .04em; text-transform: uppercase;
           color: #a16207; background: #fef9c3; border: 1px solid #fde68a; border-radius: 999px; padding: 3px 10px; }}
  h1 {{ font-size: 18px; margin: 16px 0 4px; }}
  .sub {{ font-size: 13px; color: #71717a; margin: 0 0 20px; }}
  .amount {{ font-size: 34px; font-weight: 700; margin: 8px 0 24px; }}
  .btn {{ display: block; width: 100%; text-align: center; text-decoration: none; font-size: 15px; font-weight: 600;
         padding: 12px 16px; border-radius: 10px; border: 1px solid transparent; cursor: pointer; margin-bottom: 10px; }}
  .btn-pay {{ background: #18181b; color: #fff; }}
  .btn-secondary {{ background: transparent; color: #dc2626; border-color: #e4e4e7; }}
  .btn-ghost {{ background: transparent; color: #71717a; border: none; font-weight: 500; padding: 8px; }}
  .note {{ font-size: 12px; color: #a1a1aa; text-align: center; margin-top: 14px; line-height: 1.5; }}
  @media (prefers-color-scheme: dark) {{
    body {{ background: #09090b; color: #fafafa; }}
    .card {{ background: #18181b; border-color: #27272a; box-shadow: none; }}
    .btn-pay {{ background: #fafafa; color: #18181b; }}
    .btn-secondary {{ border-color: #27272a; }}
  }}
</style>
</head>
<body>
  <div class="card">
    <span class="badge">Sandbox · Test</span>
    <h1>{provider}</h1>
    <p class="sub">Simulated checkout — no real payment is processed.</p>
    <div class="amount">{amount}</div>
    <a class="btn btn-pay" href="{pay_url}">{"Hold" if hold else "Pay"} {amount}</a>
    <a class="btn btn-secondary" href="{fail_url}">Simulate a declined payment</a>
    <a class="btn btn-ghost" href="{cancel_url}">Cancel</a>
    <p class="note">This is a built-in sandbox gateway for demos and testing.<br>No card is charged and no money moves.</p>
  </div>
</body>
</html>"""

    @route("/online_payment/sandbox/ach/{txn_ref}", methods=["GET"], auth="public")
    async def sandbox_ach_link(self, request: Request, txn_ref: str):
        """Built-in sandbox 'bank link' page for the ACH mandate flow.

        The sandbox integration's create_ach_session redirects the payer here. The
        tester authorizes a bank account; the button hits /api/online_payment/ach/return
        exactly as a real hosted bank-link flow would — running the confirm_mandate →
        submit_debit path for real. No bank is contacted and no money moves.
        """
        # Public gateway page — run as system (see payment_return), on the attempt's secret.
        elevate_ctx.set(True)
        transaction = await self._payment_payer_transaction({**request.query_params, "txn": txn_ref})
        if not transaction:
            return self._payment_plain_page(t("Payment Error"), t("Transaction not found."), 404)

        await transaction.fetch_related("integration", "currency")
        integration = transaction.integration
        if not integration or not integration.is_sandbox:
            return self._payment_plain_page(t("Not Found"), "", 404)

        # A closed set, never echoed: it used to be written into the page's link verbatim.
        mode = "micro_deposits" if request.query_params.get("mode") == "micro_deposits" else "instant"
        code = transaction.currency.name if transaction.currency else ""
        number_format = await ambient_number_locale()
        amount = f"{format_monetary(transaction.amount, transaction.currency, locale=number_format)} {code}".strip()
        provider = integration.get_payment_display_name()

        ref = quote(transaction.reference, safe="")
        authorize_url = transaction.with_checkout_token(
            f"/api/online_payment/ach/return?txn={ref}&mode={mode}&sandbox_result=success"
        )
        cancel_url = transaction.with_checkout_token(f"/api/online_payment/cancel?txn={ref}")
        verify_hint = (
            "You'll confirm two micro-deposits before this account can be charged."
            if mode == "micro_deposits"
            else "This account is verified instantly."
        )

        return HTMLResponse(
            self._render_sandbox_ach_page(
                html.escape(provider), html.escape(amount), html.escape(authorize_url, quote=True),
                html.escape(cancel_url, quote=True), html.escape(verify_hint),
            )
        )

    def _render_sandbox_ach_page(self, provider, amount, authorize_url, cancel_url, verify_hint) -> str:
        """Self-contained, theme-aware sandbox bank-link page (no external assets)."""
        return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sandbox Bank Link · {provider}</title>
<style>
  :root {{ color-scheme: light dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
         padding: 24px; font-family: Geist, ui-sans-serif, system-ui, -apple-system, sans-serif;
         background: #f5f5f5; color: #18181b; }}
  .card {{ width: 100%; max-width: 420px; background: #fff; border: 1px solid #e4e4e7; border-radius: 14px;
          padding: 28px; box-shadow: 0 8px 30px rgba(0,0,0,.06); }}
  .badge {{ display: inline-block; font-size: 11px; font-weight: 600; letter-spacing: .04em; text-transform: uppercase;
           color: #a16207; background: #fef9c3; border: 1px solid #fde68a; border-radius: 999px; padding: 3px 10px; }}
  h1 {{ font-size: 18px; margin: 16px 0 4px; }}
  .sub {{ font-size: 13px; color: #71717a; margin: 0 0 20px; }}
  .amount {{ font-size: 34px; font-weight: 700; margin: 8px 0 8px; }}
  .verify {{ font-size: 12px; color: #71717a; margin: 0 0 20px; }}
  .btn {{ display: block; width: 100%; text-align: center; text-decoration: none; font-size: 15px; font-weight: 600;
         padding: 12px 16px; border-radius: 10px; border: 1px solid transparent; cursor: pointer; margin-bottom: 10px; }}
  .btn-pay {{ background: #18181b; color: #fff; }}
  .btn-ghost {{ background: transparent; color: #71717a; border: none; font-weight: 500; padding: 8px; }}
  .note {{ font-size: 12px; color: #a1a1aa; text-align: center; margin-top: 14px; line-height: 1.5; }}
  @media (prefers-color-scheme: dark) {{
    body {{ background: #09090b; color: #fafafa; }}
    .card {{ background: #18181b; border-color: #27272a; box-shadow: none; }}
    .btn-pay {{ background: #fafafa; color: #18181b; }}
  }}
</style>
</head>
<body>
  <div class="card">
    <span class="badge">Sandbox · Test</span>
    <h1>{provider} — Bank Debit (ACH)</h1>
    <p class="sub">Simulated bank link — no real account is used and no money moves.</p>
    <div class="amount">{amount}</div>
    <p class="verify">{verify_hint}</p>
    <a class="btn btn-pay" href="{authorize_url}">Authorize bank debit</a>
    <a class="btn btn-ghost" href="{cancel_url}">Cancel</a>
    <p class="note">This is a built-in sandbox gateway for demos and testing.<br>No bank account is charged and no money moves.</p>
  </div>
</body>
</html>"""

    # Sandbox "save a card" page — the stand-in for a gateway's hosted setup flow. Each
    # outcome is what a real gateway can hand back: a card that pays, a card that saves but
    # declines every later charge (a renewal that goes to dunning), a card refused at entry,
    # or the customer backing out.
    _SANDBOX_SETUP_OUTCOMES = ("saved", "saved_declining", "declined", "cancelled")

    @route("/online_payment/sandbox/setup/{reference}", methods=["GET"], auth="public")
    async def sandbox_card_setup(self, request: Request, reference: str):
        """Built-in sandbox 'save your card' page, opened by the sandbox's create_setup_session.

        The reference is the session's own secret, as a hosted gateway's session URL is; where
        each button leads was fixed when the session was opened.
        """
        session = await env_ctx.get().valstore("online_payment").get(f"sandbox_setup:{reference}")
        if not session or session.get("result"):
            return self._payment_plain_page(t("Not Found"), "", 404)
        base = f"/online_payment/sandbox/setup/{quote(reference, safe='')}"
        links = {outcome: html.escape(f"{base}/{outcome}", quote=True)
                 for outcome in self._SANDBOX_SETUP_OUTCOMES}
        return HTMLResponse(self._render_sandbox_setup_page(links))

    @route("/online_payment/sandbox/setup/{reference}/{outcome}", methods=["GET"], auth="public")
    async def sandbox_card_setup_outcome(self, request: Request, reference: str, outcome: str):
        """Record the tester's choice once, and return them as the gateway would."""
        if outcome not in self._SANDBOX_SETUP_OUTCOMES:
            return self._payment_plain_page(t("Not Found"), "", 404)
        store = env_ctx.get().valstore("online_payment")
        key = f"sandbox_setup:{reference}"
        session = await store.get(key)
        if not session or session.get("result"):
            return self._payment_plain_page(t("Not Found"), "", 404)
        session["result"] = outcome
        await store.set(key, session, ttl=max(await store.ttl(key), 60))
        if outcome == "cancelled":
            return RedirectResponse(url=session["cancel_url"], status_code=303)
        target = session["return_url"]
        sep = "&" if "?" in target else "?"
        return RedirectResponse(url=f"{target}{sep}session_id={quote(reference, safe='')}",
                                status_code=303)

    def _render_sandbox_setup_page(self, links) -> str:
        """Self-contained, theme-aware sandbox card-setup page (no external assets)."""
        return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sandbox Card Setup</title>
<style>
  :root {{ color-scheme: light dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
         padding: 24px; font-family: Geist, ui-sans-serif, system-ui, -apple-system, sans-serif;
         background: #f5f5f5; color: #18181b; }}
  .card {{ width: 100%; max-width: 420px; background: #fff; border: 1px solid #e4e4e7; border-radius: 14px;
          padding: 28px; box-shadow: 0 8px 30px rgba(0,0,0,.06); }}
  .badge {{ display: inline-block; font-size: 11px; font-weight: 600; letter-spacing: .04em; text-transform: uppercase;
           color: #a16207; background: #fef9c3; border: 1px solid #fde68a; border-radius: 999px; padding: 3px 10px; }}
  h1 {{ font-size: 18px; margin: 16px 0 4px; }}
  .sub {{ font-size: 13px; color: #71717a; margin: 0 0 20px; }}
  .btn {{ display: block; width: 100%; text-align: center; text-decoration: none; font-size: 15px; font-weight: 600;
         padding: 12px 16px; border-radius: 10px; border: 1px solid transparent; cursor: pointer; margin-bottom: 10px; }}
  .btn-pay {{ background: #18181b; color: #fff; }}
  .btn-secondary {{ background: transparent; color: #18181b; border-color: #e4e4e7; }}
  .btn-danger {{ background: transparent; color: #dc2626; border-color: #e4e4e7; }}
  .btn-ghost {{ background: transparent; color: #71717a; border: none; font-weight: 500; padding: 8px; }}
  .note {{ font-size: 12px; color: #a1a1aa; text-align: center; margin-top: 14px; line-height: 1.5; }}
  @media (prefers-color-scheme: dark) {{
    body {{ background: #09090b; color: #fafafa; }}
    .card {{ background: #18181b; border-color: #27272a; box-shadow: none; }}
    .btn-pay {{ background: #fafafa; color: #18181b; }}
    .btn-secondary {{ color: #fafafa; border-color: #27272a; }}
    .btn-danger {{ border-color: #27272a; }}
  }}
</style>
</head>
<body>
  <div class="card">
    <span class="badge">Sandbox · Test</span>
    <h1>Save a card</h1>
    <p class="sub">Simulated card setup — nothing is charged now.</p>
    <a class="btn btn-pay" href="{links['saved']}">Save card</a>
    <a class="btn btn-secondary" href="{links['saved_declining']}">Save a card that declines later charges</a>
    <a class="btn btn-danger" href="{links['declined']}">Simulate a declined card</a>
    <a class="btn btn-ghost" href="{links['cancelled']}">Cancel</a>
    <p class="note">This is a built-in sandbox gateway for demos and testing.<br>No card is charged and no money moves.</p>
  </div>
</body>
</html>"""

    # =========================================================================
    # ACH bank-debit mandate flow (setup → hosted link return → verify)
    # =========================================================================

    async def _ach_redirect_after(self, transaction, notify_title, notify_message, color):
        """Redirect the payer back to the stored return path (or the portal invoice)
        after an ACH setup/submit step, carrying a toast."""
        redirect_url = self._get_redirect_url(
            transaction, "success" if color == "green" else "failed"
        )
        if redirect_url:
            return RedirectResponse(url=redirect_url)
        notify = urlencode(
            {"notify_title": notify_title, "notify_message": notify_message, "notify_color": color}
        )
        if transaction.financial_document_id:
            return RedirectResponse(
                url=f"/portal/invoices/{int(transaction.financial_document_id)}?{notify}"
            )
        # The message can be an exception's text — escaped, never markup.
        return self._payment_plain_page(notify_title, notify_message)

    async def _link_payment_integration(self, link, integration_id):
        """The gateway a payment-link payer asked for, if the link lets them have it.

        A link pinned to one gateway pays through that one only — the pin is the
        merchant's decision, and the request is the payer's.
        """
        Integration = get_model("Integration")
        try:
            integration_id = int(integration_id)
        except (TypeError, ValueError):
            raise MissingError("Payment integration not found.")
        if link.integration_id and link.integration_id != integration_id:
            raise UserError(t("That payment method is not available."))
        integration = await Integration.filter(id=integration_id).first()
        if not integration:
            raise MissingError("Payment integration not found.")
        if not await integration.is_payment_enabled():
            raise UserError("Payment integration is not enabled.")
        return integration

    @route("/api/online_payment/ach/setup", methods=["POST"], auth="public")
    async def ach_setup(self, request: Request):
        """Start the ACH mandate flow from a portal payment link. Creates a debit
        transaction and hands the payer off to the provider's bank-link UI.

        JSON body: {link_code, token, integration_id, verification_mode?, return_path?}

        The response carries the attempt's `checkout_token`; `/ach/verify` requires it.
        """
        # Public gateway callback — run as system (see payment_return).
        elevate_ctx.set(True)
        data = await request.json()

        link_code = data.get("link_code")
        link_token = data.get("token")
        integration_id = data.get("integration_id")
        verification_mode = (
            "micro_deposits" if data.get("verification_mode") == "micro_deposits" else "instant"
        )
        PaymentTransaction = get_model("PaymentTransaction")
        return_path = PaymentTransaction.safe_return_path(
            data.get("return_path") or data.get("return_to")
        )

        PaymentLink = get_model("PaymentLink")
        link = await PaymentLink.find_by_code(link_code, link_token)
        if not link:
            raise AccessError("Invalid or expired payment link.")

        is_valid, reason = await link.is_valid()
        if not is_valid:
            raise UserError(reason)

        await link.fetch_related("financial_document", "currency", "contact", "company")

        integration = await self._link_payment_integration(link, integration_id)
        if not await integration.supports_ach():
            raise UserError("This provider does not support bank debit (ACH).")
        await self._payment_assert_offered(
            integration.id,
            "Bank Account (ACH)",
            float(link.amount),
            link.currency.name if link.currency else "",
        )

        if not return_path and link.financial_document:
            return_path = f"/portal/invoices/{link.financial_document.id}"

        transaction = await PaymentTransaction.create(
            integration=integration.id,
            payment_link=link.id,
            financial_document=link.financial_document.id if link.financial_document else None,
            amount=link.amount,
            currency=link.currency.id if link.currency else None,
            contact=link.contact.id if link.contact else None,
            company=link.company.id if link.company else None,
            is_ach=True,
            payment_method_type="ach",
            return_path=return_path,
            state="Pending",
        )
        transaction = transaction[0]

        # Where the bank-link flow sends the payer back: the ACH return endpoint, carrying
        # this attempt's secret. A gateway reads these exactly as it does for a card session.
        base_url = await get_app_config("base_url", link.company_id) or ""
        await transaction.update(
            return_url=transaction.with_checkout_token(
                f"{base_url}/api/online_payment/ach/return"
            ),
            cancel_url=transaction.with_checkout_token(f"{base_url}/api/online_payment/cancel"),
        )

        result = await integration.create_ach_session(transaction, verification_mode)
        result["transaction_id"] = transaction.id
        result["reference"] = transaction.reference
        result["checkout_token"] = transaction.checkout_token
        return JSONResponse(result)

    @route("/api/online_payment/ach/return", methods=["GET"], auth="public")
    async def ach_return(self, request: Request):
        """Handle return from the provider's hosted bank-link flow. Confirms the
        mandate, saves it, and — if instantly verified — submits the debit
        (→ Settling). Micro-deposit mandates stop here until the customer verifies."""
        # Public gateway callback — run as system (see payment_return).
        elevate_ctx.set(True)
        params = dict(request.query_params)

        transaction = await self._payment_payer_transaction(params)
        if not transaction:
            return self._payment_plain_page(
                t("Payment Error"), t("This payment link is not valid or has expired."), 404
            )

        # The bank-link return happens once. A replay — after the debit was submitted, or
        # after the mandate was saved for micro-deposit verification — must not re-run it:
        # a failure on the second pass used to mark a Settling debit Failed and reverse its
        # posted Payment.
        await transaction.fetch_related("integration")
        if transaction.state != "Pending" or transaction.payment_token_id:
            return await self._ach_redirect_after(
                transaction,
                t("Bank Payment Submitted"),
                t("Your bank payment is already being processed."),
                "green" if transaction.state in ("Settling", "Captured") else "orange",
            )

        try:
            mandate = await transaction.integration.confirm_ach_mandate(transaction, params)
            token = await transaction.apply_ach_mandate(mandate)
            if not token:
                raise UserError("The bank mandate could not be established.")

            if token.verification_status == "Verified":
                await transaction.submit_ach()
                return await self._ach_redirect_after(
                    transaction,
                    t("Bank Payment Submitted"),
                    t("Your bank debit was submitted and is settling. This can take a few business days."),
                    "green",
                )

            # Micro-deposit path: mandate saved, awaiting verification.
            return await self._ach_redirect_after(
                transaction,
                t("Verify Your Bank Account"),
                t("We sent two small deposits to your bank. Confirm the amounts to complete payment."),
                "orange",
            )
        except Exception as e:
            logger.warning("Transaction %s: bank link failed: %s", transaction.reference, e)
            await transaction.record_payer_abandoned(
                status="failed", error_message=str(e), raw_response=params
            )
            return await self._ach_redirect_after(
                transaction, t("Bank Link Failed"), str(e), "red"
            )

    @route("/api/online_payment/ach/verify", methods=["POST"], auth="public")
    async def ach_verify(self, request: Request):
        """Confirm a micro-deposit-verified mandate and submit the pending debit.

        JSON body: {reference, checkout_token, amounts: [int, int]}  (amounts in cents)
        """
        # Public gateway callback — run as system (see payment_return).
        elevate_ctx.set(True)
        data = await request.json()
        amounts = data.get("amounts") or []

        transaction = await self._payment_payer_transaction(
            {"txn": data.get("reference"), "checkout_token": data.get("checkout_token")}
        )
        if not transaction:
            raise MissingError("Transaction not found.")
        if transaction.state != "Pending":
            raise UserError(t("This payment has already been submitted."))

        await transaction.fetch_related("integration", "payment_token")
        token = transaction.payment_token
        if not token:
            raise UserError("No bank mandate is attached to this transaction.")

        result = await transaction.integration.verify_ach_micro_deposits(token, amounts)
        if not result.get("verified"):
            raise UserError(result.get("error_message") or "The deposit amounts did not match.")

        token.verification_status = "Verified"
        await token.save()

        await transaction.submit_ach()
        return JSONResponse(
            {
                "status": transaction.state,
                "reference": transaction.reference,
                "message": "Bank account verified — your payment is now settling.",
            }
        )

    # =========================================================================
    # Payment Link API (for portal PaymentButton component)
    # =========================================================================

    @route("/api/online_payment/link/initiate", methods=["POST"], auth="public")
    async def link_initiate_payment(self, request: Request):
        """
        Initiate payment from a payment link.
        """
        # Public gateway callback — run as system (see payment_return).
        elevate_ctx.set(True)
        data = await request.json()

        link_code = data.get("link_code")
        token = data.get("token")
        integration_id = data.get("integration_id")
        method_type = data.get("method_type")
        PaymentTransaction = get_model("PaymentTransaction")
        # App path for the post-payment redirect — client-supplied, so same-site only.
        return_path = PaymentTransaction.safe_return_path(
            data.get("return_path") or data.get("return_to")
        )

        PaymentLink = get_model("PaymentLink")
        link = await PaymentLink.find_by_code(link_code, token)

        if not link:
            raise AccessError("Invalid or expired payment link.")

        is_valid, reason = await link.is_valid()
        if not is_valid:
            raise UserError(reason)

        await link.fetch_related("financial_document", "currency", "contact", "company")

        integration = await self._link_payment_integration(link, integration_id)
        await self._payment_assert_offered(
            integration.id,
            method_type,
            float(link.amount),
            link.currency.name if link.currency else "",
        )

        # Default return path to portal invoice page if not provided
        if not return_path and link.financial_document:
            return_path = f"/portal/invoices/{link.financial_document.id}"

        # Create transaction with return_path stored
        transaction = await PaymentTransaction.create(
            integration=integration.id,
            payment_link=link.id,
            financial_document=link.financial_document.id if link.financial_document else None,
            amount=link.amount,
            currency=link.currency.id if link.currency else None,
            contact=link.contact.id if link.contact else None,
            company=link.company.id if link.company else None,
            return_path=return_path,
        )

        # Fold the chosen method's surcharge/discount into the charged amount.
        if method_type:
            await transaction.apply_method_charge(method_type)

        base_url = await get_app_config("base_url", link.company.id if link.company else None) or ""
        return_url = f"{base_url}/api/online_payment/return"
        cancel_url = f"{base_url}/api/online_payment/cancel"

        result = await transaction.initiate_payment(
            return_url=return_url,
            cancel_url=cancel_url,
        )
        result["return_url"] = transaction[0].return_url

        return JSONResponse(result)
