# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Customer-portal route for updating a subscription's saved payment method.

Extends the portal controller so it inherits auth, theming and the contact-
scoping helpers. The card capture itself is delegated to whatever online-payment
gateway is configured, via the provider-agnostic setup-session hooks on
``Integration`` (Stripe hosts the card form in Checkout setup mode).
"""

import html as _html
import json as _json

from fastapi import Request
from fastapi.responses import RedirectResponse, HTMLResponse, JSONResponse

from fullfinity.engine.base import env_ctx, elevate, get_model, t, Q
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.template_compiler import currency_display_dict, format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.exceptions import AccessError, MissingError, UserError


class SubscriptionPortalController(Controller):
    @staticmethod
    def _subscription_portal_quantity(raw) -> int:
        """The quantity a customer may set on their own subscription: a whole number of at
        least 1. The page's input enforced that only in the browser, so a posted `0.01` (or
        `inf`) set a 1%-of-a-seat subscription — and prorated a credit for the rest."""
        try:
            value = float(raw) if raw not in (None, "") else 1.0
        except (TypeError, ValueError):
            raise UserError(t("Enter a whole number of at least 1."))
        if not value.is_integer() or value < 1:
            raise UserError(t("Enter a whole number of at least 1."))
        return int(value)

    _name = "subscription_portal"
    # `web`, NOT `portal`: there is one base controller, and the portal is itself an
    # extension of it, so its helpers are reachable through the shared composition. Naming
    # `portal` registers an extension of a base nothing declares — the bucket is never
    # consumed and every route below is silently dropped, which is what happened here.
    __inherit__ = "web"

    # The document type these routes act on, as the portal's action check reads it.
    _SUBSCRIPTION_DOCUMENT = {"model": "Subscription", "contact_field": "contact"}

    async def _get_scoped_subscription(self, record_id: int, action_name: str):
        """Resolve a subscription the logged-in portal user is allowed to manage
        (scoped to their commercial entity), mirroring the portal action route —
        including its check that the caller may run ``action_name`` on it, so a card
        or plan page refuses whoever its button would not be drawn for."""
        env = env_ctx.get()
        user = env.user
        await user.fetch_related("contact")
        Subscription = get_model("Subscription")
        query = Subscription.filter(id=record_id)
        if await self._is_portal_user(user):
            if not user.contact:
                raise AccessError(t("No contact linked to your account."))
            contact_ids = await self._get_contact_ids_for_portal(user.contact)
            query = query.filter(contact__in=contact_ids)
        sub = await query.first()
        if not sub:
            raise AccessError(t("Subscription not found."))
        await self._refuse_unless_may_act(self._SUBSCRIPTION_DOCUMENT, sub, action_name)
        return sub

    async def _resolve_tokenizing_integration(self, company):
        """Pick the first enabled online-payment gateway that can save a card."""
        Integration = get_model("Integration")
        company_id = company.id if company else None
        integrations = await Integration.get_payment_integrations(company_id=company_id)
        for integration in integrations:
            if await integration.supports_tokenization():
                return integration
        return None

    @route(
        "/portal/subscriptions/{record_id:int}/update-card",
        methods=["GET"],
        auth="user",
    )
    async def subscription_update_card(self, request: Request, record_id: int):
        sub = await self._get_scoped_subscription(record_id, "action_portal_update_payment_method")
        with elevate():
            await sub.fetch_related("company", "contact")
            Configuration = get_model("Configuration")
            enabled = await Configuration.get_config(
                "subscription_portal_self_service", sub.company.id if sub.company else None
            )
            if enabled is False:
                raise AccessError(t("Self-service management is not enabled."))

            integration = await self._resolve_tokenizing_integration(sub.company)
            if not integration:
                raise UserError(t("No payment gateway is available to save a card."))

            base = str(request.base_url).rstrip("/")
            return_url = f"{base}/portal/subscriptions/{record_id}/card-return"
            # Bound to this subscription: the return can only complete the session opened here.
            result = await integration.open_card_setup(
                f"subscription:{sub.id}", sub.contact, sub.company, return_url=return_url
            )
        redirect_url = result.get("redirect_url") if result else None
        if not redirect_url:
            raise UserError(t("Could not start the card-update flow."))
        return RedirectResponse(url=redirect_url, status_code=303)

    @route(
        "/portal/subscriptions/{record_id:int}/card-return",
        methods=["GET"],
        auth="user",
    )
    async def subscription_card_return(self, request: Request, record_id: int):
        sub = await self._get_scoped_subscription(record_id, "action_portal_update_payment_method")
        session_id = request.query_params.get("session_id")
        detail_url = f"/portal/subscriptions/{record_id}"
        if not session_id:
            return RedirectResponse(url=detail_url, status_code=303)

        with elevate():
            await sub.fetch_related("company", "contact")
            integration = await self._resolve_tokenizing_integration(sub.company)
            if not integration:
                return RedirectResponse(url=detail_url, status_code=303)

            # Only the session opened for THIS subscription, once; never another contact's card.
            # The reference arrives in a URL the customer controls.
            token = await integration.complete_card_setup(
                f"subscription:{sub.id}", session_id, sub.contact, sub.company
            )
            if not token:
                return RedirectResponse(url=detail_url, status_code=303)
            sub.payment_token = token
            await sub.save()
            # What is owed is charged now, not at the next scheduled retry days later; paid up, the
            # subscription — and whatever it provides — is back before this page loads.
            paid = await sub.charge_overdue_now()
            if not paid and sub.state == "Active" and sub.billing_status == "Suspended":
                # Not charged: the scheduled retries carry on, now with the new card.
                await sub.update(billing_status="Past Due")

        return RedirectResponse(url=detail_url, status_code=303)

    # ---------------------------------------------------------------- change plan
    async def _eligible_plans(self, sub):
        """Active plans the subscriber may switch to (the merchant's catalog),
        excluding the one they're already on."""
        RecurringPlan = get_model("RecurringPlan")
        return (
            await RecurringPlan.filter(Q(active=True) & ~Q(id=sub.recurring_plan_id))
            .prefetch_related("currency")
            .order_by("name ASC")
            .all()
        )

    def _render_change_plan_page(self, sub, plans, number_format=None):
        def money(plan):
            return format_monetary(plan.recurring_total, plan.currency, locale=number_format)

        # The interactive form + live proration preview is a window.fullfinity island
        # (ChangePlanPreview), fed the eligible plans as props — no hand-rolled page script.
        plan_props = [
            {"id": p.id, "name": p.name,
             "priceLabel": f"{money(p)} / {p.interval_count} {p.interval_unit.lower()}"}
            for p in plans
        ]
        props = {
            "subId": sub.id,
            "plans": plan_props,
            "currentPlan": sub.recurring_plan.name if sub.recurring_plan else "",
        }
        data_props = _json.dumps(props).replace("'", "&#39;")
        # The island redraws figures (the proration preview) with `fullfinity.formatMoney`,
        # which reads the reader's punctuation from here — the same as `money()` above.
        number_locale_json = _json.dumps(number_format or {}).replace("<", "\\u003c")
        mount = (f"<div data-component=\"ChangePlanPreview\" data-props='{data_props}'></div>"
                 if plan_props else '<p class="muted">No other plans are available right now.</p>')

        return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Change Plan</title>
<style>
  body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--theme-background,#f5f5f5);color:var(--theme-text,#1a1a1a);margin:0;padding:24px}}
  .card{{max-width:520px;margin:0 auto;background:var(--theme-surface,#fff);border:1px solid rgba(0,0,0,.08);border-radius:12px;padding:24px}}
  h1{{font-size:1.25rem;margin:0 0 4px}} .muted{{color:#888;font-size:.9rem;margin:0 0 16px}}
  .opt{{display:flex;align-items:center;gap:12px;padding:12px 14px;border:1px solid rgba(0,0,0,.12);border-radius:10px;margin:8px 0;cursor:pointer}}
  .opt:hover{{border-color:var(--theme-primary,#1a1a1a)}}
  .opt-name{{font-weight:600;flex:1}} .opt-price{{color:#555}}
  .qty{{display:flex;align-items:center;gap:8px;margin:16px 0}}
  .qty input{{width:88px;padding:8px;border:1px solid rgba(0,0,0,.2);border-radius:8px;font-size:1rem}}
  button{{width:100%;padding:12px;border:0;border-radius:10px;background:var(--theme-primary,#1a1a1a);color:#fff;font-size:1rem;font-weight:600;cursor:pointer}}
  a.back{{display:inline-block;margin-top:14px;color:#888;font-size:.9rem;text-decoration:none}}
  .note{{font-size:.82rem;color:#888;margin-top:10px}}
  .preview{{background:var(--theme-background,#f5f5f5);border:1px solid rgba(0,0,0,.1);border-radius:10px;padding:12px 14px;margin:12px 0;font-size:.92rem;font-weight:500}}
</style>
<script>window.__ffNumberLocale = {number_locale_json};</script>
<script type="module" src="/core/static/src/js/framework.js"></script>
<script type="module" src="/subscriptions/static/src/js/components.js"></script>
</head>
<body><div class="card">
  <h1>Change plan</h1>
  <p class="muted">You're on <strong>{_html.escape(sub.recurring_plan.name if sub.recurring_plan else '')}</strong>. Pick a new plan below.</p>
  {mount}
  <noscript><p class="muted">Please enable JavaScript to change your plan.</p></noscript>
  <a class="back" href="/portal/subscriptions/{sub.id}">← Back</a>
</div></body></html>"""

    @route(
        "/portal/subscriptions/{record_id:int}/change-plan",
        methods=["GET"],
        auth="user",
        login_url="/portal/login",
    )
    async def subscription_change_plan_page(self, request: Request, record_id: int):
        sub = await self._get_scoped_subscription(record_id, "action_portal_change_plan")
        with elevate():
            await sub.fetch_related("company", "recurring_plan")
            Configuration = get_model("Configuration")
            enabled = await Configuration.get_config(
                "subscription_portal_self_service", sub.company.id if sub.company else None
            )
            if enabled is False:
                raise AccessError(t("Self-service management is not enabled."))
            plans = await self._eligible_plans(sub)
        # Resolved here rather than inside the sync renderer: the figures' punctuation follows
        # the subscriber's language, and only an async caller can look that up.
        return HTMLResponse(self._render_change_plan_page(sub, plans, await ambient_number_locale()))

    @route(
        "/portal/subscriptions/{record_id:int}/change-plan",
        methods=["POST"],
        auth="user",
        login_url="/portal/login",
    )
    async def subscription_change_plan_submit(self, request: Request, record_id: int):
        sub = await self._get_scoped_subscription(record_id, "action_portal_change_plan")
        form = await request.form()
        detail_url = f"/portal/subscriptions/{record_id}"
        try:
            new_plan_id = int(form.get("plan"))
        except (TypeError, ValueError):
            return RedirectResponse(url=f"{detail_url}/change-plan", status_code=303)
        quantity = self._subscription_portal_quantity(form.get("quantity"))

        with elevate():
            await sub.fetch_related("company", "recurring_plan")
            Configuration = get_model("Configuration")
            enabled = await Configuration.get_config(
                "subscription_portal_self_service", sub.company.id if sub.company else None
            )
            if enabled is False:
                raise AccessError(t("Self-service management is not enabled."))
            # Only allow switching to an eligible (active, different) plan.
            eligible = {p.id for p in await self._eligible_plans(sub)}
            if new_plan_id not in eligible:
                return RedirectResponse(url=f"{detail_url}/change-plan", status_code=303)
            await sub.action_change_plan(new_plan_id, quantity=quantity)

        return RedirectResponse(url=detail_url, status_code=303)

    @route(
        "/portal/subscriptions/{record_id:int}/change-plan/preview",
        methods=["POST"],
        auth="user",
        login_url="/portal/login",
    )
    async def subscription_change_plan_preview(self, request: Request, record_id: int):
        """Live proration preview for the change-plan page — what the customer pays now + per period,
        before they commit. No side effects (Subscription.preview_change)."""
        sub = await self._get_scoped_subscription(record_id, "action_portal_change_plan")
        form = await request.form()
        try:
            new_plan_id = int(form.get("plan"))
        except (TypeError, ValueError):
            return JSONResponse({"error": "invalid_plan"}, status_code=400)
        quantity = self._subscription_portal_quantity(form.get("quantity"))
        with elevate():
            await sub.fetch_related("company")
            eligible = {p.id for p in await self._eligible_plans(sub)}
            if new_plan_id not in eligible:
                return JSONResponse({"error": "ineligible_plan"}, status_code=400)
            return JSONResponse(await sub.preview_change(new_plan_id, quantity=quantity))
