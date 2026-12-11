# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Customer-portal route for updating a subscription's saved payment method.

Extends the portal controller so it inherits auth, theming and the contact-
scoping helpers. The card capture itself is delegated to whatever online-payment
gateway is configured, via the provider-agnostic setup-session hooks on
``Integration`` (Stripe hosts the card form in Checkout setup mode).
"""


from fastapi import Request
from fastapi.responses import RedirectResponse, JSONResponse

from fullfinity.engine.base import as_company, company_today, env_ctx, elevate, get_model, readable_date, t
from fullfinity.engine.i18n import t_plural
from fullfinity.engine.locale_format import format_date, reader_locale_tag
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

    async def _render_self_service(self, request: Request, sub, page: str, **page_context):
        """A self-service page INSIDE the portal, under the subscription it is opened from —
        its header, menu and breadcrumb (Portal / Subscriptions / SUB-0001 / `page`), and the
        portal's own theme in light and dark mode (`portal_self_service.jinja`)."""
        user = env_ctx.get().user
        await user.fetch_related("contact")
        portal_documents = await self._get_portal_documents()
        doc_config = next((config for config in portal_documents.values()
                           if config["model"] == "Subscription"), None)
        if doc_config is None:
            # The portal's Subscriptions section is switched off: so is everything under it.
            raise MissingError(t("Subscriptions are not available in the portal."))
        context = {
            "doc": sub,
            "current_template": doc_config,
            "user": user,
            "contact": user.contact,
            "is_portal_user": await self._is_portal_user(user),
            "portal_documents": portal_documents,
            "doc_page": page,
            "page_title": page,
            **page_context,
        }
        return await self._render_portal_page(request, "subscriptions_portal_self_service", context)

    def _change_plan_props(self, sub, plans, number_format=None):
        """The ChangePlanPreview island's props: the plans offered, priced for the reader."""
        def money(plan):
            return format_monetary(plan.recurring_total, plan.currency, locale=number_format)

        current_quantity = sub.unit_quantity()
        return {
            "subId": sub.id,
            "plans": [
                {"id": p.id, "name": p.name,
                 "priceLabel": t("{price} {interval}", price=money(p),
                                 interval=sub._interval_label(p)),
                 "asksQuantity": self._plan_asks_quantity(p)}
                for p in plans
            ],
            "currentPlan": sub.recurring_plan.name if sub.recurring_plan else "",
            "currentQuantity": int(current_quantity) if current_quantity else 1,
            # A trial has no period to wait out other than the trial itself.
            "trial": sub.state == "Trial",
        }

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
            # Only the plans the subscriber's plan lists (Customers Can Switch To).
            plans = await sub.customer_plan_choices()
            # The figures' punctuation follows the subscriber's language.
            props = self._change_plan_props(sub, plans, await ambient_number_locale())
        return await self._render_self_service(
            request, sub, t("Change Plan"),
            page_subtitle=t("You're on {plan}. Pick a new plan below.",
                            plan=sub.recurring_plan.name if sub.recurring_plan else ""),
            island={"component": "ChangePlanPreview", "props": props} if plans else None,
            empty_message=t("No other plans are available right now."),
            noscript_message=t("Please enable JavaScript to change your plan."),
        )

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
        with elevate():
            await sub.fetch_related("company", "recurring_plan")
            Configuration = get_model("Configuration")
            enabled = await Configuration.get_config(
                "subscription_portal_self_service", sub.company.id if sub.company else None
            )
            if enabled is False:
                raise AccessError(t("Self-service management is not enabled."))
            # Only a plan the subscriber's plan lists; when it happens is not theirs to pick —
            # a dearer plan now, a cheaper one when the paid period ends (`customer_change_plan`).
            plans = await sub.customer_plan_choices()
            if new_plan_id not in {p.id for p in plans}:
                raise AccessError(t("This subscription can't be switched to that plan."))
            quantity = self._plan_change_quantity(plans, new_plan_id, form.get("quantity"))
            await sub.customer_change_plan(new_plan_id, quantity=quantity)

        return RedirectResponse(url=detail_url, status_code=303)

    @route(
        "/portal/subscriptions/{record_id:int}/change-plan/preview",
        methods=["POST"],
        auth="user",
        login_url="/portal/login",
    )
    async def subscription_change_plan_preview(self, request: Request, record_id: int):
        """Live proration preview for the change-plan page — what the customer pays now + per period,
        and when the change happens, before they commit. No side effects
        (`Subscription.customer_preview_plan_change`)."""
        sub = await self._get_scoped_subscription(record_id, "action_portal_change_plan")
        form = await request.form()
        try:
            new_plan_id = int(form.get("plan"))
        except (TypeError, ValueError):
            return JSONResponse({"error": "invalid_plan"}, status_code=400)
        with elevate():
            await sub.fetch_related("company")
            plans = await sub.customer_plan_choices()
            if new_plan_id not in {p.id for p in plans}:
                return JSONResponse({"error": "ineligible_plan"}, status_code=400)
            quantity = self._plan_change_quantity(plans, new_plan_id, form.get("quantity"))
            return JSONResponse(await sub.customer_preview_plan_change(new_plan_id,
                                                                       quantity=quantity))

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
            # A change waiting for the period to end: keeping the line as it is calls it off.
            "scheduled": bool(line.scheduled_change),
        }
        return await self._render_self_service(
            request, sub, t("Change Line"),
            page_subtitle=line.description or "",
            page_paragraphs=[t("This line changes to {change}.", change=line.scheduled_change)]
            if line.scheduled_change else [],
            island={"component": "ChangeLineForm", "props": props},
            noscript_message=t("Please enable JavaScript to change this line."),
        )

    @staticmethod
    def _line_period(sub):
        """How often the subscription bills, in words ("every month"), as its previews say it."""
        return sub._interval_label(sub)

    @route(
        "/portal/subscriptions/{record_id:int}/lines/{line_id:int}/change/preview",
        methods=["POST"],
        auth="user",
        login_url="/portal/login",
    )
    async def subscription_change_line_preview(self, request: Request, record_id: int, line_id: int):
        """What the change bills now and each period after, and when it happens, before it is
        confirmed (`Subscription.customer_preview_line_change`). No side effects."""
        sub, line, choices = await self._scoped_line_change(record_id, line_id)
        product, quantity = self._requested_line_change(line, choices, await request.form())
        with elevate(), as_company(sub.company_id):
            preview = await sub.customer_preview_line_change(line, product=product, quantity=quantity)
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
        """Make the change (`Subscription.customer_change_line`) and say how it went: done,
        scheduled for the end of the period (it costs less), kept as it was, taken on to deliver
        first (billed once it is done), or declined — in which case nothing changed
        (`undone_if_declined`) and the customer is sent to update their card."""
        sub, line, choices = await self._scoped_line_change(record_id, line_id)
        product, quantity = self._requested_line_change(line, choices, await request.form())
        with elevate(), as_company(sub.company_id):
            outcome = await sub.undone_if_declined(
                lambda: sub.customer_change_line(line, product=product, quantity=quantity))
        return JSONResponse(self._line_change_answer(sub, choices, outcome))

    def _line_change_answer(self, sub, choices, outcome):
        """What the page shows once a change is made — one sentence, and where to go next."""
        detail_url = f"/portal/subscriptions/{sub.id}"
        charge = outcome.get("charge")
        if outcome.get("kept"):
            return {"status": "done", "redirect": detail_url,
                    "message": t("Your line stays as it is.")}
        if outcome.get("scheduled"):
            return {"status": "done", "redirect": detail_url,
                    "message": t("Your line changes when the period you've paid for ends. Nothing "
                                 "is charged now.")}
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
        explain = t("Your subscription keeps running until {date}, the end of the period you have "
                    "paid for. Nothing is billed while it is paused, and it starts again on its own.",
                    date=format_date(starts, reader_locale_tag()))
        return await self._render_self_service(
            request, sub, t("Pause"),
            page_title=t("Pause your subscription"),
            page_paragraphs=[explain],
            pause_choices=self._pause_choices(sub, starts),
            submit_label=t("Pause Subscription"),
        )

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
        # What the customer is giving up, by name: the breadcrumb's number is not something
        # anyone recognises, the plan is.
        plan = sub.recurring_plan.name if sub.recurring_plan else sub.display_name
        # When access stops, for every state a customer can cancel from. A cancellation keeps
        # what was granted until `current_period_end` (`cron_close_churned` closes it then), so
        # a trial runs to the end of its trial as an active subscription runs to the end of the
        # period paid for. Only without such a date does it end at once.
        until = (sub.current_period_end
                 if sub.current_period_end and sub.state in ("Active", "Trial") else None)
        if until and sub.state == "Trial":
            keeps = t("Your trial of {plan} continues until {date} and then ends. Nothing is "
                      "billed.", plan=plan, date=readable_date(until))
        elif until:
            keeps = t("You keep {plan} until {date}, the end of the period you have paid for. "
                      "Nothing is billed after that.", plan=plan, date=readable_date(until))
        else:
            keeps = t("{plan} ends now, and nothing more is billed.", plan=plan)
        return await self._render_self_service(
            request, sub, t("Cancel"),
            page_title=t("Cancel your subscription"),
            page_paragraphs=[keeps],
            offer_pause=may_pause,
            confirm_label=t("Cancel Subscription"),
            back_label=t("Keep My Subscription"),
        )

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
