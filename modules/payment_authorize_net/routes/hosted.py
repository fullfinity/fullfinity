# SPDX-License-Identifier: Apache-2.0
"""Authorize.Net Accept Hosted routes.

Accept Hosted needs the one-time token POSTed to Authorize.Net's hosted page — the island
only does GET redirects, so `/pay/{ref}` renders a tiny auto-submit form. After payment
Authorize.Net returns to `/return`; the webhook does the real confirmation.
"""

import html

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse

from fullfinity.engine.base import elevate_ctx, env_ctx, get_model, t
from fullfinity.engine.controller import Controller, route


class AuthorizeNetController(Controller):
    _name = "payment_authorize_net"
    __inherit__ = "web"

    @route("/payment_authorize_net/pay/{txn_ref}", methods=["GET"], auth="public")
    async def pay(self, request: Request, txn_ref: str):
        """Auto-submit the Accept Hosted token to Authorize.Net's hosted payment page."""
        transaction = await self._authnet_transaction(request, txn_ref)
        if not transaction:
            return self._authnet_page(t("Payment Error"), t("Transaction not found."), 404)
        env = env_ctx.get()
        await transaction.fetch_related("integration")

        token = await env.valstore("payment_authorize_net").get(f"token:{txn_ref}")
        if not token:
            return self._authnet_page(
                t("Payment session expired"), t("Please start the payment again."), 400
            )
        # The provider owns endpoint resolution (and with it the sandbox override), so the
        # form posts wherever `_authnet_request` would have called.
        if not transaction.integration:
            return self._authnet_page(
                t("Payment Error"), t("This transaction has no payment provider."), 400
            )
        hosted_url = (await transaction.integration._authnet_hosted_url())
        return HTMLResponse(
            f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Redirecting…</title></head>
<body onload="document.forms[0].submit()"
      style="font-family:ui-sans-serif,system-ui,sans-serif;text-align:center;padding:3rem;color:#3f3f46;">
  <p>Redirecting to secure payment…</p>
  <form method="post" action="{html.escape(hosted_url, quote=True)}">
    <input type="hidden" name="token" value="{html.escape(token, quote=True)}">
    <noscript><button type="submit">Continue to payment</button></noscript>
  </form>
</body></html>"""
        )

    @route("/payment_authorize_net/return", methods=["GET", "POST"], auth="public")
    async def authorize_net_return(self, request: Request):
        """Accept Hosted returns here after payment. Confirmation is done by the
        authcapture webhook; this just returns the payer to the document.

        The method name is namespaced, not just the path. Every web surface composes into
        ONE `web` controller and its routes merge into a dict keyed by METHOD NAME, so a
        second `payment_return` anywhere in the tree does not add a route — it replaces the
        one already there. Naming this `payment_return` silently unregistered
        `/api/online_payment/return`, the endpoint every provider (redirect, embedded JS
        and payment link alike) sends the payer back to. Gated by
        `check --only controllers`."""
        txn_ref = request.query_params.get("txn")
        transaction = await self._authnet_transaction(request, txn_ref) if txn_ref else None
        # Same-site only — `//elsewhere.example` passed the old leading-"/" check, and a
        # browser follows it off-site.
        return_path = (
            get_model("PaymentTransaction").safe_return_path(transaction.return_path)
            if transaction
            else None
        )
        if return_path:
            return RedirectResponse(url=return_path)
        return self._authnet_page(
            t("Payment received"), t("Thank you — your payment is being processed.")
        )

    async def _authnet_transaction(self, request: Request, txn_ref: str):
        """The attempt named by `txn_ref`, only for a browser that presents its checkout
        token. The payer is usually anonymous, so the read runs elevated — which is exactly
        why the token, not the guessable reference, is what authorises it: the hosted page
        hands out a one-time payment token for the attempt."""
        elevate_ctx.set(True)
        transaction = await get_model("PaymentTransaction").filter(reference=txn_ref).first()
        if not transaction or not transaction.checkout_token_matches(
            request.query_params.get("checkout_token")
        ):
            return None
        return transaction

    def _authnet_page(self, title: str, message: str, status_code: int = 200) -> HTMLResponse:
        return HTMLResponse(
            f"<h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>", status_code=status_code
        )
