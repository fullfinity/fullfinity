# SPDX-License-Identifier: Apache-2.0
"""Public newsletter-signup endpoint for the website builder's signup section.

Mirrors the contact-form pattern (`website/routes/contact.py`): a public POST that reads the
placed section's settings, then subscribes the visitor to the configured audience list. Consent
is done properly — when double-opt-in is on (the default), the subscription starts Pending and a
confirmation email carrying a signed `confirm` token is sent; the visitor is only mailed campaigns
after they click it (the resolver requires Confirmed). All work runs under `elevate()` because the
visitor is anonymous.

The confirmation email is sent, in our name and with our branding, to an address a stranger typed.
So the route carries the same abuse gate as the contact form — the ALTCHA proof-of-work — plus a
per-IP cap; the per-address cap and the escaping of every visitor-supplied value live in
`AudienceList.public_signup`, which does the subscribing. Without those it was a branded phishing
relay: any text, any number of times, to any inbox.
"""

import logging

from fastapi import Request

from fullfinity.engine.altcha import verify_solution
from fullfinity.engine.base import env_ctx, get_model, elevate, t
from fullfinity.engine.base import client_ip
from fullfinity.engine.controller import Controller, route

logger = logging.getLogger(__name__)

# How many signups one client address may submit per window. A person subscribes once; a form
# posting past it is a script. (The per-inbox cap on confirmation mail lives with the signup itself,
# `AudienceList.public_signup`, so every public form gets it.)
_SIGNUPS_PER_IP = 10
_WINDOW_SECONDS = 3600


async def _over_limit(key: str, limit: int, window: int) -> bool:
    """Count one hit on `key` in a fixed window; True once the window holds more than `limit`.

    Fails CLOSED: if the counter cannot be read the hit counts as over the limit, because the
    thing being limited is outbound mail to strangers and the safe default is not to send it.
    """
    try:
        store = env_ctx.get().valstore("campaign_website")
        return await store.hit(key, limit, window)
    except Exception:
        logger.exception("campaign_website: rate-limit store unavailable; refusing the signup")
        return True


class NewsletterController(Controller):
    _name = "campaign_newsletter"

    @route("/website/newsletter/subscribe", methods=["POST"], auth="public")
    async def subscribe(self, request: Request):
        body = await request.json()
        section_id = body.get("section_id")
        fields = body.get("fields") or {}
        email = (fields.get("email") or "").strip().lower()

        # Proof-of-work first, and spent on every attempt whatever the outcome (single-use).
        if not verify_solution(body.get("altcha") or ""):
            return {"success": False, "message": t("Human verification failed. Please try again.")}
        if not email or "@" not in email:
            return {"success": False, "message": t("Please enter a valid email address.")}
        # The socket peer. Behind the bundled proxy the ASGI server has already resolved it from
        # the trusted forwarding header; a client-supplied X-Forwarded-For is never read here.
        visitor_ip = client_ip(request)
        if await _over_limit(f"signup_ip:{visitor_ip}", _SIGNUPS_PER_IP, _WINDOW_SECONDS):
            return {"success": False, "message": t("Too many signups from your network. Please try again later.")}

        with elevate():
            audience_list = await self._resolve_list(section_id)
            if not audience_list:
                return {"success": False, "message": t("This signup form is not linked to a list yet.")}
            subscription = await audience_list.public_signup(email, name=fields.get("name"))
            settings = await self._section_settings(section_id)
            if subscription.opt_in_state == "Pending":
                message = settings.get("pending_message") or (
                    "Almost there! Check your inbox to confirm your subscription."
                )
            else:
                message = settings.get("success_message") or "Thanks for subscribing!"
            return {"success": True, "message": message}

    async def _section_settings(self, section_id) -> dict:
        if not section_id:
            return {}
        section = await get_model("WebsitePageSection").filter(id=section_id).first()
        return (section.settings_data or {}) if section else {}

    async def _resolve_list(self, section_id):
        """The audience list the section targets: its configured `list_id`, else the first
        public list (a sensible default so a freshly-dropped section still works)."""
        AudienceList = get_model("AudienceList")
        settings = await self._section_settings(section_id)
        list_id = settings.get("list_id")
        if list_id:
            found = await AudienceList.filter(id=int(list_id)).first()
            if found:
                return found
        return await AudienceList.filter(is_public=True, active=True).order_by("id ASC").first()


class NewsletterChrome(Controller):
    """Offers the newsletter sign-up to the site's chrome.

    A footer style with a newsletter box (the mega footer) draws it only when this app is
    installed — without an audience list there is nothing to join. It used to be a plain form
    posting to the contact endpoint, which takes JSON with a section and a solved spam check, so
    every sign-up from it failed. Chrome reads `newsletter_signup` and mounts the island named
    here; the island posts to this module's route with no section, which resolves the first
    public list.
    """

    __inherit__ = "web"

    async def _chrome_context(self, context: dict, request_context: dict) -> None:
        await super()._chrome_context(context, request_context)
        context["newsletter_signup"] = {"component": "NewsletterSignup"}
