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

from fullfinity.engine.base import as_company, company_today, env_ctx, elevate, get_model, t, Q
from fullfinity.engine.i18n import t_plural
from fullfinity.engine.locale_format import format_date, reader_locale_tag
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.template_compiler import currency_display_dict, format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.exceptions import AccessError, MissingError, UserError
from fullfinity.engine.module_registry import framework_script_tags, stamped_asset_url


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
        """Active plans the subscriber may switch to (the merchant's catalog), priced in the
        currency they are billed in, excluding the one they're already on."""
        RecurringPlan = get_model("RecurringPlan")
        return (
            await RecurringPlan.filter(
                Q(active=True) & ~Q(id=sub.recurring_plan_id)
                & (Q(currency=sub.currency_id) | Q(currency__isnull=True)))
            .prefetch_related("currency", "lines")
            .order_by("name ASC")
            .all()
        )

    @staticmethod
    def _plan_change_timing(raw):
        """When the customer chose the change to happen: now, or at the end of the period."""
        return raw if raw in ("Now", "At Period End") else "Now"

    @staticmethod
    def _plan_asks_quantity(plan):
        """Whether `plan` is sold by the unit (users, licences): it has a recurring line priced per unit."""
        return any(pl.per_unit and pl.charge_type == "Recurring" for pl in plan.lines or [])

    def _plan_change_quantity(self, plans, plan_id, raw):
        """The quantity posted for `plan_id`, or None for a plan with no line priced per unit."""
        plan = next((p for p in plans if p.id == plan_id), None)
        if plan is None or not self._plan_asks_quantity(plan):
            return None
        return self._subscription_portal_quantity(raw)

    def _render_change_plan_page(self, sub, plans, number_format=None):
        def money(plan):
            return format_monetary(plan.recurring_total, plan.currency, locale=number_format)

        # The interactive form + live proration preview is a window.fullfinity island
        # (ChangePlanPreview), fed the eligible plans as props — no hand-rolled page script.
        plan_props = [
            {"id": p.id, "name": p.name,
             "priceLabel": t("{price} {interval}", price=money(p),
                             interval=sub._interval_label(p)),
             "asksQuantity": self._plan_asks_quantity(p)}
            for p in plans
        ]
        current_quantity = sub.unit_quantity()
        props = {
            "subId": sub.id,
            "plans": plan_props,
            "currentPlan": sub.recurring_plan.name if sub.recurring_plan else "",
            "currentQuantity": int(current_quantity) if current_quantity else 1,
            # A trial has no period to wait out other than the trial itself.
            "trial": sub.state == "Trial",
        }
        data_props = _json.dumps(props).replace("'", "&#39;")
        # The island redraws figures (the proration preview) with `fullfinity.formatMoney`,
        # which reads the reader's punctuation from here — the same as `money()` above.
        number_locale_json = _json.dumps(number_format or {}).replace("<", "\\u003c")
        mount = (f"<div data-component=\"ChangePlanPreview\" data-props='{data_props}'></div>"
                 if plan_props else
                 f'<p class="muted">{_html.escape(t("No other plans are available right now."))}</p>')
        title = _html.escape(t("Change plan"))
        on_plan = t("You're on {plan}. Pick a new plan below.",
                    plan=sub.recurring_plan.name if sub.recurring_plan else "")

        return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--theme-background,#f5f5f5);color:var(--theme-text,#1a1a1a);margin:0;padding:24px}}
  .card{{max-width:520px;margin:0 auto;background:var(--theme-surface,#fff);border:1px solid rgba(0,0,0,.08);border-radius:12px;padding:24px}}
  h1{{font-size:1.25rem;margin:0 0 4px}} .muted{{color:#888;font-size:.9rem;margin:0 0 16px}}
  .opt{{display:flex;align-items:center;gap:12px;padding:12px 14px;border:1px solid rgba(0,0,0,.12);border-radius:10px;margin:8px 0;cursor:pointer}}
  .opt:hover{{border-color:var(--theme-primary,#1a1a1a)}}
  .opt-name{{font-weight:600;flex:1}} .opt-price{{color:#555}}
  .qty{{display:flex;align-items:center;gap:8px;margin:16px 0}}
  .when{{border:0;padding:0;margin:16px 0 0}} .when legend{{font-weight:600;margin-bottom:4px}}
  .qty input{{width:88px;padding:8px;border:1px solid rgba(0,0,0,.2);border-radius:8px;font-size:1rem}}
  button{{width:100%;padding:12px;border:0;border-radius:10px;background:var(--theme-primary,#1a1a1a);color:#fff;font-size:1rem;font-weight:600;cursor:pointer}}
  a.back{{display:inline-block;margin-top:14px;color:#888;font-size:.9rem;text-decoration:none}}
  .note{{font-size:.82rem;color:#888;margin-top:10px}}
  .preview{{background:var(--theme-background,#f5f5f5);border:1px solid rgba(0,0,0,.1);border-radius:10px;padding:12px 14px;margin:12px 0;font-size:.92rem;font-weight:500}}
</style>
<script>window.__ffNumberLocale = {number_locale_json};</script>
{framework_script_tags()}
<script type="module" src="{stamped_asset_url("/subscriptions/static/src/js/components.js")}"></script>
</head>
<body><div class="card">
  <h1>{title}</h1>
  <p class="muted">{_html.escape(on_plan)}</p>
  {mount}
  <noscript><p class="muted">{_html.escape(t("Please enable JavaScript to change your plan."))}</p></noscript>
  <a class="back" href="/portal/subscriptions/{sub.id}">← {_html.escape(t("Back"))}</a>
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
            await sub.fetch_related("company", "recurring_plan", "lines")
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
        timing = self._plan_change_timing(form.get("timing"))

        with elevate():
            await sub.fetch_related("company", "recurring_plan")
            Configuration = get_model("Configuration")
            enabled = await Configuration.get_config(
                "subscription_portal_self_service", sub.company.id if sub.company else None
            )
            if enabled is False:
                raise AccessError(t("Self-service management is not enabled."))
            # Only allow switching to an eligible (active, different) plan.
            plans = await self._eligible_plans(sub)
            if new_plan_id not in {p.id for p in plans}:
                return RedirectResponse(url=f"{detail_url}/change-plan", status_code=303)
            quantity = self._plan_change_quantity(plans, new_plan_id, form.get("quantity"))
            await sub.action_change_plan(new_plan_id, quantity=quantity, timing=timing)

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
        timing = self._plan_change_timing(form.get("timing"))
        with elevate():
            await sub.fetch_related("company")
            plans = await self._eligible_plans(sub)
            if new_plan_id not in {p.id for p in plans}:
                return JSONResponse({"error": "ineligible_plan"}, status_code=400)
            quantity = self._plan_change_quantity(plans, new_plan_id, form.get("quantity"))
            return JSONResponse(await sub.preview_change(new_plan_id, quantity=quantity,
                                                         timing=timing))

    # ---------------------------------------------------------------- change one line
    # Each line the customer may change has Change on its row (the lines view's row button,
    # shown where `SubscriptionLine.portal_changeable`, for whoever may run its action on the
    # subscription). Changing a line is changing what the account subscribes to, so it is held
    # to what Change Plan is: the same self-service setting, and an account bridge classes the
    # two actions alike.
    _CHANGE_LINE_ACTION = "action_portal_change"

    async def _scoped_line_change(self, record_id: int, line_id: int):
        """The subscription, its line, and what the customer may change that line to
        (`Subscription.line_change_choices`) — or refuse."""
        sub = await self._get_scoped_subscription(record_id, self._CHANGE_LINE_ACTION)
        with elevate():
            await sub.fetch_related("company")
            enabled = await get_model("Configuration").get_config(
                "subscription_portal_self_service", sub.company.id if sub.company else None)
            if enabled is False:
                raise AccessError(t("Self-service management is not enabled."))
            line = await get_model("SubscriptionLine").filter(
                id=line_id, subscription=sub.id).first()
            choices = await sub.line_change_choices(line) if line else None
        if not choices:
            raise MissingError(t("This line can't be changed."))
        return sub, line, choices

    def _requested_line_change(self, line, choices, form):
        """The product id and quantity a posted change asks for, held to what the line offers:
        a product it lists and does not mark unavailable, a quantity only where it may change."""
        current = line.product_id
        try:
            product = int(form.get("product") or current)
        except (TypeError, ValueError):
            raise UserError(t("Choose one of the options shown."))
        offered = {c["product"].id: c for c in choices["products"]}
        if product not in offered or (product != current and offered[product]["unavailable"]):
            raise UserError(t("Choose one of the options shown."))
        quantity = line.quantity
        if choices["quantity"] and form.get("quantity") not in (None, ""):
            quantity = self._subscription_portal_quantity(form.get("quantity"))
        return product, quantity

    @route(
        "/portal/subscriptions/{record_id:int}/lines/{line_id:int}/change",
        methods=["GET"],
        auth="user",
        login_url="/portal/login",
    )
    async def subscription_change_line_page(self, request: Request, record_id: int, line_id: int):
        sub, line, choices = await self._scoped_line_change(record_id, line_id)
        locale = await ambient_number_locale()
        with elevate(), as_company(sub.company_id):
            await sub.fetch_related("currency")
            options = []
            for choice in choices["products"]:
                product = choice["product"]
                unavailable = choice["unavailable"]
                price = None
                try:
                    price = await sub.line_change_price(line, product.id)
                except UserError as refused:
                    unavailable = unavailable or str(refused)
                options.append({
                    "id": product.id,
                    "name": product.display_name,
                    "price": format_monetary(price, sub.currency, locale=locale) if price is not None else None,
                    "unavailable": None if product.id == line.product_id else unavailable,
                    "current": product.id == line.product_id,
                })
        props = {
            "subId": sub.id,
            "lineId": line.id,
            "period": self._line_period(sub),
            "products": options if len(options) > 1 else [],
            "quantity": line.quantity,
            "quantityEditable": bool(choices["quantity"]),
            "note": choices.get("note"),
            "detailUrl": f"/portal/subscriptions/{sub.id}",
        }
        return HTMLResponse(self._render_change_line_page(sub, line, props, locale))

    @staticmethod
    def _line_period(sub):
        """How often the subscription bills, in words ("every month"), as its previews say it."""
        return sub._interval_label(sub)

    def _render_change_line_page(self, sub, line, props, number_format=None):
        data_props = _json.dumps(props).replace("'", "&#39;")
        number_locale_json = _json.dumps(number_format or {}).replace("<", "\\u003c")
        return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_html.escape(t("Change Line"))}</title>
<style>
  body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--theme-background,#f5f5f5);color:var(--theme-text,#1a1a1a);margin:0;padding:24px}}
  .card{{max-width:520px;margin:0 auto;background:var(--theme-surface,#fff);border:1px solid rgba(0,0,0,.08);border-radius:12px;padding:24px}}
  h1{{font-size:1.25rem;margin:0 0 4px}} .muted{{color:#888;font-size:.9rem;margin:0 0 16px}}
  .opt{{display:flex;align-items:center;gap:12px;padding:12px 14px;border:1px solid rgba(0,0,0,.12);border-radius:10px;margin:8px 0;cursor:pointer}}
  .opt:hover{{border-color:var(--theme-primary,#1a1a1a)}}
  .opt[aria-disabled=true]{{opacity:.6;cursor:not-allowed}} .opt[aria-disabled=true]:hover{{border-color:rgba(0,0,0,.12)}}
  .opt-body{{flex:1}} .opt-name{{font-weight:600}} .opt-price{{color:#555}} .opt-why{{color:#888;font-size:.82rem;margin-top:2px}}
  .qty{{display:flex;align-items:center;gap:8px;margin:16px 0}}
  .qty input{{width:88px;padding:8px;border:1px solid rgba(0,0,0,.2);border-radius:8px;font-size:1rem}}
  button{{width:100%;padding:12px;border:0;border-radius:10px;background:var(--theme-primary,#1a1a1a);color:#fff;font-size:1rem;font-weight:600;cursor:pointer}}
  button:disabled{{opacity:.6;cursor:not-allowed}}
  a.back{{display:inline-block;margin-top:14px;color:#888;font-size:.9rem;text-decoration:none}}
  .note{{font-size:.82rem;color:#888;margin-top:10px}}
  .preview{{background:var(--theme-background,#f5f5f5);border:1px solid rgba(0,0,0,.1);border-radius:10px;padding:12px 14px;margin:12px 0;font-size:.92rem;font-weight:500}}
  .declined{{border:1px solid rgba(201,42,42,.35);background:rgba(201,42,42,.06);border-radius:10px;padding:12px 14px;margin:12px 0;font-size:.92rem}}
</style>
<script>window.__ffNumberLocale = {number_locale_json};</script>
{framework_script_tags()}
<script type="module" src="{stamped_asset_url("/subscriptions/static/src/js/components.js")}"></script>
</head>
<body><div class="card">
  <h1>{_html.escape(t("Change Line"))}</h1>
  <p class="muted">{_html.escape(line.description or "")}</p>
  <div data-component="ChangeLineForm" data-props='{data_props}'></div>
  <noscript><p class="muted">{_html.escape(t("Please enable JavaScript to change this line."))}</p></noscript>
  <a class="back" href="/portal/subscriptions/{sub.id}">{_html.escape(t("← Back"))}</a>
</div></body></html>"""

    @route(
        "/portal/subscriptions/{record_id:int}/lines/{line_id:int}/change/preview",
        methods=["POST"],
        auth="user",
        login_url="/portal/login",
    )
    async def subscription_change_line_preview(self, request: Request, record_id: int, line_id: int):
        """What the change bills now and each period after, before it is confirmed
        (`Subscription.preview_line_change`). No side effects."""
        sub, line, choices = await self._scoped_line_change(record_id, line_id)
        product, quantity = self._requested_line_change(line, choices, await request.form())
        with elevate(), as_company(sub.company_id):
            preview = await sub.preview_line_change(line, product=product, quantity=quantity)
        # Said before confirming: a product change's note, or what moving the quantity of a line
        # priced per unit does (`line_change_choices`).
        moves = product != line.product_id or (line.per_unit and quantity != line.quantity)
        preview["note"] = choices.get("note") if moves else None
        return JSONResponse(preview)

    @route(
        "/portal/subscriptions/{record_id:int}/lines/{line_id:int}/change",
        methods=["POST"],
        auth="user",
        login_url="/portal/login",
    )
    async def subscription_change_line_submit(self, request: Request, record_id: int, line_id: int):
        """Make the change (`Subscription.change_line`) and say how it went: done, taken on to
        deliver first (billed once it is done), or declined — in which case nothing changed
        (`undone_if_declined`) and the customer is sent to update their card."""
        sub, line, choices = await self._scoped_line_change(record_id, line_id)
        product, quantity = self._requested_line_change(line, choices, await request.form())
        with elevate(), as_company(sub.company_id):
            outcome = await sub.undone_if_declined(
                lambda: sub.change_line(line, product=product, quantity=quantity))
        return JSONResponse(self._line_change_answer(sub, choices, outcome))

    def _line_change_answer(self, sub, choices, outcome):
        """What the page shows once a change is made — one sentence, and where to go next."""
        detail_url = f"/portal/subscriptions/{sub.id}"
        charge = outcome.get("charge")
        if outcome.get("pending"):
            return {"status": "pending", "redirect": detail_url,
                    "message": choices.get("pending") or t(
                        "Your change is being made. You'll be charged when it's done.")}
        if charge == "Declined":
            return {"status": "declined", "card_url": f"{detail_url}/update-card",
                    "message": t("Your card was declined, so nothing was changed. Update your "
                                 "payment method and try again.")}
        if charge == "In Flight":
            message = t("Your line is changed. Your payment is still being confirmed; you don't "
                        "need to pay again.")
        elif charge == "Charged":
            message = t("Your line is changed, and the difference was charged to your card.")
        elif charge == "Paid by Credit":
            message = t("Your line is changed, and the difference was paid from your credit.")
        elif outcome.get("invoice"):
            message = t("Your line is changed. The difference is on a new invoice.")
        elif outcome.get("credit_note"):
            message = t("Your line is changed, and the difference is credited to your account.")
        else:
            message = t("Your line is changed.")
        return {"status": "done", "redirect": detail_url, "message": message}

    # ------------------------------------------------------------------ pause and cancel pages

    @staticmethod
    def _simple_page(title, body):
        """A small self-service page in the same frame as the change-plan page."""
        title = _html.escape(title)
        return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--theme-background,#f5f5f5);color:var(--theme-text,#1a1a1a);margin:0;padding:24px}}
  .card{{max-width:520px;margin:0 auto;background:var(--theme-surface,#fff);border:1px solid rgba(0,0,0,.08);border-radius:12px;padding:24px}}
  h1{{font-size:1.25rem;margin:0 0 8px}} p{{margin:0 0 14px;line-height:1.45}} .muted{{color:#888;font-size:.9rem}}
  label{{display:block;font-weight:600;margin:12px 0 6px}}
  select{{width:100%;padding:10px;border:1px solid rgba(0,0,0,.2);border-radius:8px;font-size:1rem;margin-bottom:16px}}
  button,a.btn{{display:block;box-sizing:border-box;width:100%;padding:12px;border:0;border-radius:10px;background:var(--theme-primary,#1a1a1a);color:#fff;font-size:1rem;font-weight:600;cursor:pointer;text-align:center;text-decoration:none;margin-top:10px}}
  .secondary{{background:transparent!important;color:var(--theme-text,#1a1a1a)!important;border:1px solid rgba(0,0,0,.2)!important}}
  a.back{{display:inline-block;margin-top:14px;color:#888;font-size:.9rem;text-decoration:none}}
</style></head>
<body><div class="card"><h1>{title}</h1>{body}</div></body></html>"""

    def _pause_choices(self, sub, starts):
        """(periods, label) for each pause length the plan allows, naming the day it resumes."""
        plan = sub.recurring_plan
        step = plan._relativedelta()
        tag = reader_locale_tag()
        choices = []
        for periods in range(1, plan.pause_max_periods + 1):
            resumes = format_date(starts + step * periods, tag)
            choices.append((periods, t_plural(
                "{count} billing period — resumes {date}", "{count} billing periods — resumes {date}",
                count=periods, date=resumes)))
        return choices

    @route(
        "/portal/subscriptions/{record_id:int}/pause",
        methods=["GET"],
        auth="user",
        login_url="/portal/login",
    )
    async def subscription_pause_page(self, request: Request, record_id: int):
        sub = await self._get_scoped_subscription(record_id, "action_portal_pause")
        with elevate():
            await sub._assert_customer_may_pause()
            await sub.fetch_related("recurring_plan", "company")
            starts = sub.next_invoice_date or await company_today(sub.company_id)
        options = "".join(
            f'<option value="{periods}">{_html.escape(label)}</option>'
            for periods, label in self._pause_choices(sub, starts))
        explain = t("Your subscription keeps running until {date}, the end of the period you have "
                    "paid for. Nothing is billed while it is paused, and it starts again on its own.",
                    date=format_date(starts, reader_locale_tag()))
        body = (f'<p>{_html.escape(explain)}</p><form method="post">'
                f'<label for="periods">{_html.escape(t("Pause for"))}</label>'
                f'<select id="periods" name="periods">{options}</select>'
                f'<button type="submit">{_html.escape(t("Pause Subscription"))}</button></form>'
                f'<a class="back" href="/portal/subscriptions/{sub.id}">← {_html.escape(t("Back"))}</a>')
        return HTMLResponse(self._simple_page(t("Pause your subscription"), body))

    @route(
        "/portal/subscriptions/{record_id:int}/pause",
        methods=["POST"],
        auth="user",
        login_url="/portal/login",
    )
    async def subscription_pause_submit(self, request: Request, record_id: int):
        sub = await self._get_scoped_subscription(record_id, "action_portal_pause")
        form = await request.form()
        await sub.portal_pause(form.get("periods"))
        return RedirectResponse(url=f"/portal/subscriptions/{record_id}", status_code=303)

    @route(
        "/portal/subscriptions/{record_id:int}/cancel",
        methods=["GET"],
        auth="user",
        login_url="/portal/login",
    )
    async def subscription_cancel_page(self, request: Request, record_id: int):
        sub = await self._get_scoped_subscription(record_id, "action_portal_cancel")
        with elevate():
            await sub._assert_portal_self_service()
            await sub.fetch_related("recurring_plan", "company")
            may_pause = bool(sub.recurring_plan and sub.recurring_plan.customer_pause
                             and sub.state == "Active" and not sub.pause_at_period_end)
        if sub.current_period_end and sub.state == "Active":
            keeps = t("You keep your subscription until {date}, the end of the period you have "
                      "paid for. Nothing is billed after that.",
                      date=format_date(sub.current_period_end, reader_locale_tag()))
        else:
            keeps = t("Nothing is billed after you cancel.")
        body = f'<p>{_html.escape(keeps)}</p>'
        if may_pause:
            # The alternative a customer about to leave is offered: a break, not a goodbye.
            body += (f'<p class="muted">{_html.escape(t("Only need a break? Pause instead, and it starts again on its own."))}</p>'
                     f'<a class="btn" href="/portal/subscriptions/{sub.id}/pause">{_html.escape(t("Pause Instead"))}</a>')
        body += (f'<form method="post"><button type="submit" class="{"secondary" if may_pause else ""}">'
                 f'{_html.escape(t("Cancel Subscription"))}</button></form>'
                 f'<a class="back" href="/portal/subscriptions/{sub.id}">← {_html.escape(t("Keep My Subscription"))}</a>')
        return HTMLResponse(self._simple_page(t("Cancel your subscription"), body))

    @route(
        "/portal/subscriptions/{record_id:int}/cancel",
        methods=["POST"],
        auth="user",
        login_url="/portal/login",
    )
    async def subscription_cancel_submit(self, request: Request, record_id: int):
        sub = await self._get_scoped_subscription(record_id, "action_portal_cancel")
        await sub.portal_cancel()
        return RedirectResponse(url=f"/portal/subscriptions/{record_id}", status_code=303)
