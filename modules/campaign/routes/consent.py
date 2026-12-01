# SPDX-License-Identifier: Apache-2.0
"""Public consent surface — the correct-by-default unsubscribe / preferences / confirm pages.

These render on the **website-independent public shell**: this controller inherits core's
``web`` controller (``__inherit__ = "web"``) so it reuses the same minimal header/footer and
render pipeline every public page gets, with NO dependency on the website module (``campaign``
is base). All reads/writes run under ``elevate()`` because the visitor is anonymous — the only
mutations are their own consent (suppress an address, flip a subscription), nothing sensitive.

Tokens are the stateless HMAC signatures from ``models/_tokens.py`` — an unsubscribe link must
work when Gmail POSTs it from the ``List-Unsubscribe`` header without a session.
"""

import os

from fastapi import Request
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.base import elevate, get_model, t, Q
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.jinja_filters import install_translation_global

from ..models._tokens import read_token, token_campaign

_template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates", "consent")
_consent_env = install_translation_global(
    Environment(loader=FileSystemLoader(_template_dir), autoescape=True)
)




class CampaignConsentController(Controller):
    __inherit__ = "web"

    async def _consent_shell(self, request: Request, path: str, name: str):
        """Build the themed render context for a consent page on the public shell."""
        self._current_request = request
        self._preview_mode = False
        self._draft_settings = None
        self._preview_theme_module_id = None
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result, None, None
        page = self._create_dynamic_page(name, meta_description=t("Manage your email preferences."))
        request_context = await self._get_request_context(request, path)
        render_context = await self._build_render_context(page, [], request_context)
        return page, request_context, render_context

    async def _consent_render(self, request, template_name, page, request_context, render_context, **extra):
        render_context.update(extra)
        content = _consent_env.get_template(template_name).render(**render_context)
        html = await self._render_page(page, [content], render_context)
        return await self._build_response(request, html, request_context)

    async def _apply_unsubscribe(self, contact_id: int, list_id: int, campaign_id: int = 0):
        """Suppress the contact's email globally and opt them out of the given list (or all
        of their lists when list_id is 0), and count the unsubscribe against the campaign
        whose email carried the link. Idempotent."""
        Contact = get_model("Contact")
        SuppressionList = get_model("SuppressionList")
        ListSubscription = get_model("ListSubscription")
        contact = await Contact.filter(id=contact_id).first()
        if not contact:
            return None
        if contact.email:
            await SuppressionList.suppress_email(contact.email, reason="One-click unsubscribe")
        sub_q = Q(contact=contact_id) & Q(opt_out=False)
        if list_id:
            sub_q = sub_q & Q(audience_list=list_id)
        for sub in await ListSubscription.filter(sub_q).all():
            await sub.opt_out_of_list("One-click unsubscribe")
        if campaign_id:
            # The campaign's Unsubscribed figure and the recipient's status read this flag;
            # nothing set it, so every campaign reported 0 unsubscribes.
            recipients = await get_model("CampaignRecipient").filter(
                campaign=campaign_id, contact=contact_id, unsubscribed=False).all()
            if recipients:
                await get_model("CampaignRecipient").update(
                    recipients, unsubscribed=True, state="Unsubscribed")
        return contact

    # --------------------------------------------------------------- routes

    @route("/campaign/unsubscribe/{token}", methods=["GET"], auth="public")
    async def consent_unsubscribe(self, request: Request, token: str):
        """Ask, never act. Mail security scanners and link previewers fetch every URL in a
        message, so a GET that unsubscribed would remove people who never clicked anything.
        The page names the address and posts back here to do it."""
        parsed = read_token("unsub", token)
        page, request_context, render_context = await self._consent_shell(request, "campaign/unsubscribe", "Unsubscribe")
        if request_context is None:
            return page
        if not parsed:
            return await self._consent_render(request, "invalid.jinja", page, request_context, render_context)
        contact_id, _ = parsed
        with elevate():
            contact = await get_model("Contact").filter(id=contact_id).first()
        return await self._consent_render(
            request, "unsubscribe_confirm.jinja", page, request_context, render_context,
            email=(contact.email if contact else ""),
            action_url=f"/campaign/unsubscribe/{token}",
            manage_url=f"/campaign/preferences/{token}",
        )

    @route("/campaign/unsubscribe/{token}", methods=["POST"], auth="public")
    async def consent_unsubscribe_post(self, request: Request, token: str):
        """Two callers, one action. A mail client's RFC 8058 one-click POST carries
        ``List-Unsubscribe=One-Click`` and is answered with a bare 200; the confirm page's
        own form is answered with the "you've been unsubscribed" page.

        No CSRF token: the signed token in the URL IS the authority, and anyone holding it can
        already POST here directly — a cross-site form adds nothing an attacker lacks."""
        from fastapi.responses import PlainTextResponse

        parsed = read_token("unsub", token)
        form = await request.form()
        one_click = form.get("List-Unsubscribe") == "One-Click"
        if one_click:
            if parsed:
                with elevate():
                    await self._apply_unsubscribe(parsed[0], parsed[1], token_campaign("unsub", token))
            return PlainTextResponse("OK", status_code=200)

        page, request_context, render_context = await self._consent_shell(request, "campaign/unsubscribe", "Unsubscribe")
        if request_context is None:
            return page
        if not parsed:
            return await self._consent_render(request, "invalid.jinja", page, request_context, render_context)
        with elevate():
            contact = await self._apply_unsubscribe(parsed[0], parsed[1], token_campaign("unsub", token))
        return await self._consent_render(
            request, "unsubscribed.jinja", page, request_context, render_context,
            email=(contact.email if contact else ""),
            manage_url=f"/campaign/preferences/{token}",
        )

    @route("/campaign/preferences/{token}", methods=["GET"], auth="public")
    async def consent_preferences(self, request: Request, token: str):
        parsed = read_token("unsub", token)
        page, request_context, render_context = await self._consent_shell(request, "campaign/preferences", "Email Preferences")
        if request_context is None:
            return page
        if not parsed:
            return await self._consent_render(request, "invalid.jinja", page, request_context, render_context)
        contact_id, _ = parsed
        with elevate():
            AudienceList = get_model("AudienceList")
            ListSubscription = get_model("ListSubscription")
            Contact = get_model("Contact")
            # Show only the lists belonging to this contact's own company (plus
            # company-less ones). This route is public — no user, so no ambient company
            # filter — and unscoped it presented EVERY company's public lists on one
            # preference page, disclosing their names to someone who is not their contact.
            contact = await Contact.filter(id=contact_id).first()
            list_scope = Q(is_public=True) & Q(active=True)
            if contact and contact.company_id:
                list_scope &= (
                    Q(company__id__eq=contact.company_id) | Q(company__isnull=True)
                )
            lists = await AudienceList.filter(list_scope).order_by("name ASC").all()
            subs = {
                s.audience_list_id: s
                for s in await ListSubscription.filter(contact=contact_id).all()
            }
            rows = [
                {
                    "id": l.id,
                    "name": l.name,
                    "description": l.description or "",
                    "subscribed": bool(subs.get(l.id) and not subs[l.id].opt_out),
                }
                for l in lists
            ]
        return await self._consent_render(
            request, "preferences.jinja", page, request_context, render_context,
            token=token, lists=rows,
        )

    @route("/campaign/preferences/{token}", methods=["POST"], auth="public")
    async def consent_preferences_save(self, request: Request, token: str):
        parsed = read_token("unsub", token)
        page, request_context, render_context = await self._consent_shell(request, "campaign/preferences", "Email Preferences")
        if request_context is None:
            return page
        if not parsed:
            return await self._consent_render(request, "invalid.jinja", page, request_context, render_context)
        contact_id, _ = parsed
        form = await request.form()
        selected = {int(k.split("_", 1)[1]) for k in form.keys() if k.startswith("list_")}
        with elevate():
            AudienceList = get_model("AudienceList")
            Contact = get_model("Contact")
            SuppressionList = get_model("SuppressionList")
            contact = await Contact.filter(id=contact_id).first()
            # Same scoping as the display path above: without it a submitted form could
            # subscribe or opt this contact out of another company's lists.
            list_scope = Q(is_public=True) & Q(active=True)
            if contact and contact.company_id:
                list_scope &= (
                    Q(company__id__eq=contact.company_id) | Q(company__isnull=True)
                )
            for l in await AudienceList.filter(list_scope).all():
                if l.id in selected:
                    await l.subscribe(contact_id)
                    # Re-subscribing anywhere clears a prior global suppression of the address.
                    if contact and contact.email:
                        hit = await SuppressionList.filter(email=contact.email.strip().lower(), active=True).first()
                        if hit:
                            await hit.update(active=False)
                else:
                    ListSubscription = get_model("ListSubscription")
                    sub = await ListSubscription.filter(audience_list=l.id, contact=contact_id).first()
                    if sub and not sub.opt_out:
                        await sub.opt_out_of_list("Preference update")
        return await self._consent_render(
            request, "preferences_saved.jinja", page, request_context, render_context,
            manage_url=f"/campaign/preferences/{token}",
        )

    @route("/campaign/confirm/{token}", methods=["GET"], auth="public")
    async def consent_confirm(self, request: Request, token: str):
        """Double-opt-in confirmation — a page with one button, never the confirmation itself.

        A scanner fetching the link would otherwise confirm an address on its owner's behalf,
        which is precisely what double opt-in exists to prevent."""
        parsed = read_token("confirm", token)
        page, request_context, render_context = await self._consent_shell(request, "campaign/confirm", "Confirm Subscription")
        if request_context is None:
            return page
        if not parsed:
            return await self._consent_render(request, "invalid.jinja", page, request_context, render_context)
        return await self._consent_render(
            request, "confirm_prompt.jinja", page, request_context, render_context,
            action_url=f"/campaign/confirm/{token}",
        )

    @route("/campaign/confirm/{token}", methods=["POST"], auth="public")
    async def consent_confirm_post(self, request: Request, token: str):
        """Flips every Pending subscription for this contact (or the token's one list) to
        Confirmed."""
        parsed = read_token("confirm", token)
        page, request_context, render_context = await self._consent_shell(request, "campaign/confirm", "Confirm Subscription")
        if request_context is None:
            return page
        if not parsed:
            return await self._consent_render(request, "invalid.jinja", page, request_context, render_context)
        contact_id, list_id = parsed
        with elevate():
            ListSubscription = get_model("ListSubscription")
            q = Q(contact=contact_id) & Q(opt_in_state="Pending")
            if list_id:
                q = q & Q(audience_list=list_id)
            for sub in await ListSubscription.filter(q).all():
                await sub.confirm()
        return await self._consent_render(request, "confirmed.jinja", page, request_context, render_context)
