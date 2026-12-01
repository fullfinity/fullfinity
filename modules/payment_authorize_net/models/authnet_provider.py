# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import money_is_zero

import hashlib
import hmac
import json
import logging

import httpx

logger = logging.getLogger(__name__)

# Authorize.Net endpoints (Test vs Live keyed on the integration's mode).
#
# HOST and PATH are kept apart on purpose. `api_base_url` resolves a HOST — that is what a
# Sandbox URL replaces — and the provider appends its own path. Folding the path into the
# constant meant an override swallowed it whole and every request went to the bare host,
# which 404s. Every other provider composes host + path this way; this one was the outlier.
_API_HOST = {
    "Test": "https://apitest.authorize.net",
    "Live": "https://api.authorize.net",
}
_API_PATH = "/xml/v1/request.api"
# Where the BROWSER POSTs the Accept Hosted token to render the hosted payment form — a
# different host from the API in production, and redirected by the same override in Test.
_HOSTED_HOST = {
    "Test": "https://test.authorize.net",
    "Live": "https://accept.authorize.net",
}
_HOSTED_PATH = "/payment/payment"


class AuthorizeNetIntegration(Model):
    """Extends Integration with Authorize.Net (Accept Hosted) card + eCheck (ACH).

    Accept Hosted is a redirect flow: we fetch a one-time token, the payer completes
    payment on Authorize.Net's hosted page (cards, and eCheck when enabled), and the
    `net.authorize.payment.authcapture.created` webhook confirms. eCheck settles over a
    few business days and can be returned (NSF) — Authorize.Net does NOT webhook that, so
    a settlement poll (the integration sync cron) drives Settling → Captured/Returned.
    """

    __inherit__ = "Integration"

    authnet_api_login_id = Char(
        max_length=255, description="API Login ID", company_scoped=True,
        hint="From Authorize.Net → Account → Security Settings → API Credentials.",
    )
    authnet_transaction_key = Encrypted( description="Transaction Key", company_scoped=True,
        hint="Generated alongside the API Login ID (shown once).",
    )
    authnet_signature_key = Encrypted( description="Signature Key", company_scoped=True,
        hint="For webhook verification — a long hex key from API Credentials & Keys.",
    )
    authnet_echeck_enabled = Boolean(
        default=False, description="Enable eCheck (ACH)", company_scoped=True,
        hint="Offer bank-account (eCheck.Net / ACH) payment alongside cards. Requires the "
        "eCheck.Net service on your Authorize.Net account. USD only.",
    )

    async def _is_authnet(self) -> bool:
        await self.fetch_related("module")
        return self.module and self.module.identifier == "payment_authorize_net"

    async def _authnet_api_url(self) -> str:
        return await self.api_base_url(_API_HOST["Test"], _API_HOST["Live"]) + _API_PATH

    async def _authnet_hosted_url(self) -> str:
        return await self.api_base_url(_HOSTED_HOST["Test"], _HOSTED_HOST["Live"]) + _HOSTED_PATH

    async def _authnet_request(self, body: dict) -> dict:
        """POST a request to Authorize.Net's JSON API and parse the response.

        The response is UTF-8 with a BOM and no auth header — creds go in the body's
        merchantAuthentication. Raises UserError when the gateway cannot be reached, answers
        a non-2xx, or reports a non-Ok resultCode — carrying Authorize.Net's own reason
        (for a transaction, the transactionResponse error, which says WHY: "This transaction
        has been declined.", "A duplicate transaction has been submitted.")."""
        url = (await self._authnet_api_url())
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(url, json=body, headers={"Content-Type": "application/json"})
                resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            logger.error("Authorize.Net answered HTTP %s", e.response.status_code)
            raise UserError(t("Authorize.Net rejected the request (HTTP {status}). Please try again.",
                              status=e.response.status_code))
        except httpx.HTTPError as e:
            logger.error("Authorize.Net could not be reached: %s", type(e).__name__)
            raise UserError(t("Authorize.Net could not be reached. Please try again."))
        # Authorize.Net prefixes the JSON with a UTF-8 BOM.
        data = json.loads(resp.content.decode("utf-8-sig"))
        messages = data.get("messages") or {}
        txn_response = data.get("transactionResponse") or {}
        # A transaction request is only approved at responseCode 1 (4 = held for review,
        # which Authorize.Net still records). Declines can come back with an "Ok" envelope.
        declined = bool(txn_response) and str(txn_response.get("responseCode")) not in ("1", "4")
        if messages.get("resultCode") not in (None, "Ok") or declined:
            errors = txn_response.get("errors") or []
            detail = (errors[0].get("errorText") if errors else None) or (
                (messages.get("message") or [{}])[0].get("text")
            )
            raise UserError(t("Authorize.Net: {detail}", detail=(detail or t("request failed"))[:200]))
        return data

    def _merchant_auth(self) -> dict:
        return {"name": self.authnet_api_login_id, "transactionKey": self.authnet_transaction_key}

    async def enable_integration(self):
        if await self._is_authnet():
            if not self.authnet_api_login_id or not self.authnet_transaction_key:
                raise UserError("Please enter your Authorize.Net API Login ID and Transaction Key.")
            # eCheck has no settlement/return webhook — drive it on the integration sync
            # cron (cron_sync_all dispatches this method name).
            self.cron_sync_method = "poll_echeck_settlements"
        await super().enable_integration()

    async def supports_ach(self) -> bool:
        # eCheck (ACH) availability is the merchant's capability (they enabled eCheck.Net),
        # not the invoice currency. Cooperative override.
        if await self._is_authnet():
            return bool(self.authnet_echeck_enabled)
        return await super().supports_ach()

    # ── Accept Hosted (redirect) ──────────────────────────────────────────────
    async def create_payment_session(self, transaction, integration_type: str = "Redirect") -> dict:
        if not await self._is_authnet():
            return await super().create_payment_session(transaction, integration_type)
        if not self.authnet_api_login_id:
            raise UserError("Authorize.Net API credentials are not configured.")

        await transaction.fetch_related("currency", "company")
        # An Authorize.Net request carries NO currency: the amount is charged in the
        # currency the merchant account is set up for. So a EUR invoice sent to a USD
        # account would be charged as that many DOLLARS — refuse it instead.
        currency = transaction.currency.name.upper() if transaction.currency else "USD"
        accepted = await self._authnet_account_currencies()
        if accepted and currency not in accepted:
            raise UserError(t(
                "Your Authorize.Net account accepts {accepted} only, so it cannot take a payment in {currency}.",
                accepted=", ".join(accepted), currency=currency,
            ))
        # eCheck is USD-only; only offer the bank option when the method allows it.
        show_bank = bool(await self.supports_ach()) and currency == "USD"
        # If the customer locked to a specific method, show only that one.
        method = transaction.payment_method_type
        if method == "Bank Account (ACH)":
            show_card, show_bank = False, True
        elif method == "Card":
            show_card = True
            show_bank = False
        else:
            show_card = True

        base_url = await get_app_config("base_url", transaction.company.id if transaction.company else None) or ""
        # Both legs the payer's browser takes carry the attempt's checkout token: the hosted
        # page route hands out a one-time payment token, and the return redirects.
        return_url = transaction.with_checkout_token(
            f"{base_url}/payment_authorize_net/return?txn={transaction.reference}"
        )

        token_resp = await self._authnet_request({
            "getHostedPaymentPageRequest": {
                "merchantAuthentication": self._merchant_auth(),
                "transactionRequest": {
                    "transactionType": "authCaptureTransaction",
                    "amount": f"{float(transaction.amount):.2f}",
                    "order": {"invoiceNumber": self._authnet_invoice_number(transaction)},
                },
                "hostedPaymentSettings": {"setting": [
                    {"settingName": "hostedPaymentReturnOptions",
                     "settingValue": json.dumps({"url": return_url, "cancelUrl": return_url, "showReceipt": False})},
                    {"settingName": "hostedPaymentPaymentOptions",
                     "settingValue": json.dumps({"showCreditCard": show_card, "showBankAccount": show_bank})},
                    {"settingName": "hostedPaymentButtonOptions", "settingValue": json.dumps({"text": "Pay"})},
                ]},
            }
        })
        token = token_resp.get("token")
        if not token:
            raise UserError("Authorize.Net did not return a hosted-payment token.")

        # The token must be POSTed to the hosted page — stash it (short TTL) and send the
        # payer to our tiny auto-submit route, so the island's redirect handling works.
        env = env_ctx.get()
        # Awaited: ValStore is async. Un-awaited, the token was never stored and the hosted
        # page route read back a coroutine, so no Accept Hosted payment could start.
        await env.valstore("payment_authorize_net").set(f"token:{transaction.reference}", token, ttl=900)
        # The invoice number we sent is the match key for the webhook (order.invoiceNumber),
        # so store exactly that — Authorize.Net caps it at 20 characters, and storing the
        # untruncated reference made a longer one match no webhook at all.
        transaction.gateway_reference = self._authnet_invoice_number(transaction)
        await transaction.save()
        return {
            "integration_type": "Redirect",
            "redirect_url": transaction.with_checkout_token(
                f"{base_url}/payment_authorize_net/pay/{transaction.reference}"
            ),
        }

    def _authnet_invoice_number(self, transaction) -> str:
        """order.invoiceNumber for this attempt — Authorize.Net allows 20 characters."""
        return (transaction.reference or "")[:20]

    async def _authnet_account_currencies(self) -> list:
        """The currencies the merchant account settles in (getMerchantDetails), cached for a
        day per integration — they change only when the merchant's processor setup does."""
        store = env_ctx.get().valstore("payment_authorize_net")
        key = f"currencies:{self.id}:{self.integration_mode}"
        cached = await store.get(key)
        if cached is not None:
            return cached
        data = await self._authnet_request({
            "getMerchantDetailsRequest": {"merchantAuthentication": self._merchant_auth()}
        })
        currencies = [str(c).upper() for c in (data.get("currencies") or [])]
        await store.set(key, currencies, ttl=86400)
        return currencies

    # ── Webhooks ──────────────────────────────────────────────────────────────
    async def verify_webhook_signature(self, payload: bytes, signature: str, headers: dict = None) -> bool:
        if not await self._is_authnet():
            return await super().verify_webhook_signature(payload, signature, headers)
        if not self.authnet_signature_key:
            logger.warning(f"Authorize.Net integration {self.id} has no signature key configured")
            return False
        # Header is "sha512=HEXHASH"; the HMAC key is the signature key's bytes (hex).
        sig = (headers or {}).get("x-anet-signature") or signature or ""
        provided = sig.split("=", 1)[1] if "=" in sig else sig
        try:
            key = bytes.fromhex(self.authnet_signature_key)
        except ValueError:
            key = self.authnet_signature_key.encode()
        computed = hmac.new(key, payload, hashlib.sha512).hexdigest()
        return hmac.compare_digest(computed.upper(), provided.upper())

    async def process_webhook(self, event_type: str, payload: dict) -> dict:
        if not await self._is_authnet():
            return await super().process_webhook(event_type, payload)

        obj = payload.get("payload") or {}
        invoice = obj.get("invoiceNumber")
        trans_id = obj.get("id")

        if event_type == "net.authorize.payment.refund.created":
            return await self._authnet_refund_event(invoice, obj)
        if event_type == "net.authorize.payment.void.created":
            return {"status": "cancelled", "transaction_reference": invoice}
        if event_type != "net.authorize.payment.authcapture.created":
            # Not an outcome we act on — "unhandled" leaves the transaction's state alone.
            return {"status": "unhandled", "transaction_reference": invoice}

        # authcapture fires for BOTH cards and eCheck. Query the transaction to learn the
        # method + status: an eCheck is captured-pending-settlement (→ Settling), a card is
        # effectively captured (settles in the nightly batch, but the payment succeeded).
        # The lookup also supplies the invoice number when the notification left it out, so
        # a payment is never acknowledged without being matched to its attempt.
        detail = await self._transaction_details(trans_id) if trans_id else {}
        method_type = detail.get("method") or "CC"
        is_bank = method_type == "eCheck"
        status = (
            self._map_status(detail.get("transactionStatus") or "", is_bank) if trans_id else "captured"
        )
        return {
            "status": status,
            "transaction_reference": invoice or detail.get("invoiceNumber"),
            "gateway_status": event_type,
            "payment_method_type": "us_bank_account" if is_bank else "card",
            "payment_method_details": {"authnet_trans_id": trans_id, "method": method_type},
        }

    async def _authnet_refund_event(self, invoice, obj: dict) -> dict:
        """A refund notification reverses the SALE only when it returns the whole amount.

        "refunded" makes the transaction Refunded and reverses the entire sale, so a partial
        refund issued from the Authorize.Net Merchant Interface must not be reported as one —
        it is left for a person to reconcile (the transaction stays as it was)."""
        if not invoice:
            return {"status": "unhandled", "transaction_reference": None}
        transaction = await get_model("PaymentTransaction").find_by_gateway_reference(invoice, self.id)
        try:
            refunded = float(obj.get("authAmount"))
        except (TypeError, ValueError):
            refunded = None
        full = False
        if transaction and refunded is not None:
            await transaction.fetch_related("currency")
            short = float(transaction.amount) - refunded
            full = short <= 0 or money_is_zero(short, transaction.currency)
        return {"status": "refunded" if full else "unhandled", "transaction_reference": invoice}

    def _map_status(self, authnet_status: str, is_bank: bool) -> str:
        s = (authnet_status or "").strip()
        if s in ("settledSuccessfully", "capturedPendingSettlement") and not is_bank:
            return "captured"  # card: pending-settlement is just the nightly batch
        if s == "settledSuccessfully":
            return "captured"
        if s in ("capturedPendingSettlement", "FDSPendingReview", "FDSAuthorizedPendingReview"):
            return "settling" if is_bank else "captured"
        if s in ("returnedItem", "failedReview"):
            return "returned"
        if s in ("declined", "generalError", "expired"):
            return "failed"
        if s == "voided":
            return "cancelled"
        return "settling" if is_bank else "captured"

    async def _transaction_details(self, trans_id) -> dict:
        """getTransactionDetailsRequest → {transactionStatus, method}.

        Raises when the lookup fails. It used to return {} — and `_map_status("")` falls
        through to "captured" for a card, so an unreachable Authorize.Net reported an unpaid
        card transaction as CAPTURED to the reconciliation sweep. Each caller decides what an
        unreadable state means: the sweep reports "unknown", the webhook fails (and is retried
        by the gateway), the eCheck poll leaves the transaction Settling for the next run."""
        data = await self._authnet_request({
            "getTransactionDetailsRequest": {
                "merchantAuthentication": self._merchant_auth(),
                "transId": str(trans_id),
            }
        })
        txn = data.get("transaction") or {}
        payment = txn.get("payment") or {}
        method = "eCheck" if payment.get("bankAccount") else "CC"
        return {
            "transactionStatus": txn.get("transactionStatus"),
            "method": method,
            "invoiceNumber": (txn.get("order") or {}).get("invoiceNumber"),
            # The masked funding source, which a refund must name (Authorize.Net refunds by
            # refTransId + the last four digits; we never hold the full number).
            "payment": payment,
        }

    async def refund_transaction(self, transaction, amount: float = None) -> dict:
        """Return money for a hosted payment.

        Authorize.Net only refunds a SETTLED transaction, and the refund must name the
        original (refTransId) AND the last four digits of the card or account charged — a
        refTransId alone is rejected. A transaction still in the day's unsettled batch
        cannot be refunded at all: it is voided instead, which cancels it whole, so a
        partial amount must wait for settlement. The masked source comes from Transaction
        Details, since a hosted payment never shows us the number."""
        if not await self._is_authnet():
            return await super().refund_transaction(transaction, amount)
        trans_id = (transaction.payment_method_details or {}).get("authnet_trans_id")
        if not trans_id:
            return {"success": False,
                    "error_message": t("No Authorize.Net transaction id is recorded for this payment.")}
        refund_amount = float(amount or transaction.amount)
        try:
            detail = await self._transaction_details(trans_id)
            state = detail.get("transactionStatus") or ""
            if state in ("authorizedPendingCapture", "capturedPendingSettlement",
                         "FDSPendingReview", "FDSAuthorizedPendingReview"):
                await transaction.fetch_related("currency")
                short = float(transaction.amount) - refund_amount
                if short > 0 and not money_is_zero(short, transaction.currency):
                    return {"success": False, "error_message": t(
                        "Authorize.Net has not settled this payment yet, so it can only be "
                        "cancelled in full. Refund a partial amount after it settles."
                    )}
                await self._authnet_request({
                    "createTransactionRequest": {
                        "merchantAuthentication": self._merchant_auth(),
                        "transactionRequest": {"transactionType": "voidTransaction",
                                               "refTransId": str(trans_id)},
                    }
                })
                return {"success": True, "refund_reference": str(trans_id)}

            data = await self._authnet_request({
                "createTransactionRequest": {
                    "merchantAuthentication": self._merchant_auth(),
                    "transactionRequest": {
                        "transactionType": "refundTransaction",
                        "amount": f"{refund_amount:.2f}",
                        "payment": self._authnet_refund_source(detail.get("payment") or {}),
                        "refTransId": str(trans_id),
                        # Carries the attempt's invoice number, so the refund notification
                        # matches this transaction.
                        "order": {"invoiceNumber": self._authnet_invoice_number(transaction)},
                    },
                }
            })
            refund_id = (data.get("transactionResponse") or {}).get("transId") or str(trans_id)
            return {"success": True, "refund_reference": str(refund_id)}
        except UserError as e:
            return {"success": False, "error_message": str(e)}

    def _authnet_refund_source(self, payment: dict) -> dict:
        """The masked funding source a refundTransaction must carry: last four digits of the
        card with "XXXX" for the expiry, or the bank account as Transaction Details masks it."""
        bank = payment.get("bankAccount")
        if bank:
            return {"bankAccount": {
                "accountType": bank.get("accountType") or "checking",
                "routingNumber": bank.get("routingNumber"),
                "accountNumber": bank.get("accountNumber"),
                "nameOnAccount": bank.get("nameOnAccount"),
            }}
        card = payment.get("creditCard") or {}
        return {"creditCard": {"cardNumber": (card.get("cardNumber") or "")[-4:],
                               "expirationDate": "XXXX"}}

    # ── eCheck settlement poll (integration sync cron) ────────────────────────
    async def fetch_transaction_status(self, transaction) -> dict:
        """Read the transaction's authoritative state from the Transaction Details API.

        Authorize.Net has no settlement/return webhook for eCheck at all — polling is the
        only channel, which is why `poll_echeck_settlements` already exists. This exposes
        the same lookup through the generic seam so the reconciliation sweep covers cards
        (and a missed hosted-page return) too, not just settling eChecks.
        """
        if not await self._is_authnet():
            return await super().fetch_transaction_status(transaction)

        trans_id = ((transaction.payment_method_details or {}) if transaction else {}).get(
            "authnet_trans_id"
        )
        if not trans_id:
            # No gateway transaction id was ever recorded (the hosted page's return never
            # came back and no webhook arrived), and Authorize.Net has no lookup keyed on
            # our own reference. Report unknown so the sweep flags it for a human rather
            # than reporting a state it cannot actually see.
            return {"status": "unknown"}

        try:
            detail = await self._transaction_details(trans_id)
        except Exception as e:
            logger.error("Failed to fetch Authorize.Net transaction %s: %s", trans_id, e)
            return {"status": "unknown"}

        is_bank = bool(transaction.is_ach)
        status = self._map_status(detail.get("transactionStatus") or "", is_bank=is_bank)
        result = {"status": status, "gateway_reference": transaction.gateway_reference}
        if status == "returned":
            result["return_code"] = "R01"
            result["return_reason"] = "eCheck returned"
        return result

    async def poll_echeck_settlements(cls):
        """Drive Settling eChecks to Captured/Returned. Authorize.Net has no eCheck
        settlement/return webhook, so poll the Transaction Details API. Runs on the
        integration sync cron (cron_sync_method); idempotent."""
        env = env_ctx.get()
        Integration = get_model("Integration")
        PaymentTransaction = get_model("PaymentTransaction")

        # Not filtered on `enabled` (company_scoped; a cron has no company in force): a
        # Settling eCheck is still owed its outcome after its gateway is switched off.
        integrations = await Integration.providers("payments", enabled_only=False)
        for integ in integrations:
            if not (integ.module and integ.module.identifier == "payment_authorize_net"):
                continue
            pending = await PaymentTransaction.filter(
                integration=integ.id, state="Settling", is_ach=True
            ).all()
            for txn in pending:
                trans_id = (txn.payment_method_details or {}).get("authnet_trans_id")
                if not trans_id:
                    continue
                try:
                    detail = await integ._transaction_details(trans_id)
                except Exception:
                    # Unreadable now: it stays Settling, which is visible, and the next poll
                    # asks again. One unreachable lookup must not stop the others.
                    logger.exception("Authorize.Net eCheck %s could not be read", trans_id)
                    continue
                status = integ._map_status(detail.get("transactionStatus") or "", is_bank=True)
                if status in ("captured", "returned", "failed"):
                    with elevate():
                        await txn.process_gateway_response(
                            status=status,
                            return_code="R01" if status == "returned" else None,
                            return_reason="eCheck returned" if status == "returned" else None,
                        )
