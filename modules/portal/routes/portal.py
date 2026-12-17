# SPDX-License-Identifier: Apache-2.0
"""
Portal Controller

Provides routes for the customer/vendor self-service portal.

Portal document types are defined via PortalAction records which link to
UiView instances with types PortalList and PortalDetail. This allows
portal views to use the same UiView architecture as the main app, including
inheritance support.

PortalAction fields:
- name: Display name in navigation
- model: Target model (ManyToOne to ModelRegistry)
- icon: Bootstrap icon class
- sequence: Order in navigation
- contact_field: Field used to filter by logged-in contact
- global_filter: Q expression to filter records
- list_view: UiView with type=PortalList
- detail_view: UiView with type=PortalDetail
- groups: Access groups
"""

import hmac
import json
import os
from urllib.parse import urlencode
from datetime import datetime
from typing import Dict, Any

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from jinja2 import Environment
from markupsafe import Markup

from fullfinity.engine.base import env_ctx, elevate, get_config, get_model, language_ctx, Q, t
from fullfinity.engine.i18n import t_plural
from fullfinity.engine.action_builder import resolve_inheritance
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.controller import Controller, route, register_noninternal_home
from fullfinity.engine.module_registry import finish_public_page
from fullfinity.engine.exceptions import AccessError, InternalError, MissingError, ORMError, UserError
from fullfinity.engine.utils import bounded_int, image_url
from fullfinity.engine.module_registry import (
    get_installed_modules,
    get_module_frontend_js,
    stamped_asset_url,
)
from fullfinity.engine.reports import generate_pdf_bytes, content_disposition
from fullfinity.engine.template_compiler import currency_display_dict, number_locale
from fullfinity.engine.jinja_filters import (
    untrusted_environment,
    create_translate_function,
    install_translation_global,
    load_translations_for_language,
    match_accept_language,
)
from fullfinity.modules.core.routes.web import compose_web_block, get_base_template
from fullfinity.modules.core.timezones import TIMEZONE_CHOICES
from fullfinity.engine.locale_format import TZ_COOKIE
from fullfinity.engine.page_toast import redirect_with_toast
from fullfinity.engine.utils import utc_now
from fullfinity.modules.portal.utils.sections import portal_section, section_is_offered
from fullfinity.modules.portal.utils.view_renderer import (
    render_portal_list_view,
    render_portal_detail_view,
    collect_relation_prefixes,
    evaluate_node_visibility,
    format_portal_datetime,
    formatting_dependency_paths,
)

# There is a single sign-in page (/login). A signed-in customer has no place in the
# backoffice, so the /app gate forwards non-internal users to the portal home instead of
# looping them back to the login page. Declaring it here keeps the engine free of any
# hardcoded portal path.
register_noninternal_home("/portal")


def _currency_dict(currency):
    """Normalise whatever the template holds for a currency into the shape the engine's
    formatter expects — a Currency record on one surface, its serialized dict on another,
    and Jinja hides the difference where Python does not. The shared engine helper is the
    one definition of that shape, so a field added to Currency reaches the portal too."""
    return currency_display_dict(currency)


def build_portal_jinja_env():
    """Jinja Environment for rendering portal document content, with the portal display filters
    registered. Shared by the live render path AND the render smoke test so the two can't
    diverge — a macro using a filter one env lacks would otherwise pass in one and fail in the
    other (which is exactly how the smoke test's bare env missed `rounding_digits`).
    `rounding_digits` derives decimals from a currency's rounding step (same conversion reports
    use); `portal_datetime` writes a date/datetime (or ISO string) in the reader's locale and zone;
    `portal_money` renders an amount exactly as the report engine does.
    """
    from jinja2 import pass_context

    from fullfinity.engine.utils import rounding_to_digits
    from fullfinity.engine.template_compiler import format_monetary, format_number

    @pass_context
    def portal_money(context, amount, currency=None):
        """Format money through the ENGINE's formatter, so the portal, a PDF of the same
        document and the app all render one amount the same way. The portal used to build
        the string itself with `'%.2f'`, which silently dropped thousands separators — the
        same order read $1993.50 in the portal and $1,993.50 on its own invoice.

        `pass_context` for the same reason the `money` filter takes it: separators come from
        the currency, but the group SIZES come from the page's own language, which only the
        render context knows. The env is built once and shared, so it cannot be closed over."""
        return format_monetary(amount or 0, _currency_dict(currency), locale=context.get("_locale"))

    @pass_context
    def portal_number(context, value, precision=2):
        """A plain number with thousands grouped. Jinja's own `|format` is printf-style and
        cannot group, so this has to happen in Python — and Python's own `{:,}` can only ever
        group in American threes, which is why it goes through the engine's formatter. No
        currency speaks for a plain number, so all three properties are the page language's."""
        decimals = 2 if precision is None else int(precision)
        return format_number(value or 0, decimals, locale=context.get("_locale"))

    # The `t` global so the macros' `{{ t('…') }}` always resolves — a macro is imported, so it
    # never sees the caller's context and can ONLY read a global. The live render still puts a
    # per-request translator in context["t"] (which shadows it) so the visitor's language wins;
    # the global is what keeps a context-less render (the smoke test) from dying on undefined `t`.
    # Autoescaped: the portal prints customers' and documents' own text — names, references,
    # line descriptions — and a customer can edit some of it themselves.
    env = install_translation_global(untrusted_environment(autoescape=True))
    env.filters["rounding_digits"] = rounding_to_digits
    env.filters["portal_datetime"] = format_portal_datetime
    env.globals["portal_money"] = portal_money
    # The same shape as a JSON global, for an island's data-props: the interactive half of a
    # page must format an amount exactly like the server-rendered half beside it.
    env.globals["currency_display"] = _currency_dict
    env.globals["portal_number"] = portal_number
    return env


# How many "Needs your attention" items the portal home lists before folding the rest away.
ATTENTION_SHOWN = 3

class PortalContactIds(list):
    """The visitor's commercial entity — themselves, their company and its other contacts —
    remembering which one is the visitor (`person`), so a page scoped to a Person can narrow
    the same list to them (see `_audience_ids`). A plain list everywhere else."""

    def __init__(self, ids, person):
        super().__init__(ids)
        self.person = person


# How many items waiting on a visitor one section lists on the home page. The list page holds
# the rest; the home only has to point at them.
_ATTENTION_PER_SECTION = 5

# Results per document type on the portal's search page; "See all" opens the type's list.
_SEARCH_PER_TYPE = 5

class PortalController(Controller):
    """
    Portal controller - extends 'web' to inherit theme support.

    Uses PortalAction records to define available document types and their views.
    Templates are stored in WebBlocks:
    - portal_styles: CSS styles
    - portal_macros: Jinja macros
    - portal_layout: Page layout with sidebar
    - portal_home: Home page content
    - portal_list: Document list content
    - portal_detail: Document detail content
    """

    _name = "portal"
    __inherit__ = "web"

    # =========================================================================
    # Portal Document Discovery
    # =========================================================================

    async def _get_portal_documents(self) -> dict:
        """
        Get all portal document types from PortalAction records.

        Returns dict of {identifier: config} for active portal actions.
        """
        env = env_ctx.get()
        PortalAction = get_model("PortalAction")

        # The portal navigation is built from framework config — PortalAction plus the
        # ModelRegistry (action.model) and UiView (list/detail views + their inheritance
        # chain) it points at. That metadata is identical for every user and is not the
        # customer's data, so read it under elevate() rather than granting a portal
        # (core_portal) user blanket read on the app's model/view catalog (which the
        # generic API would then expose). The customer's own DOCUMENTS are still queried
        # under their ACL + record rules further down, so isolation is unaffected.
        with elevate():
            # Get all active portal actions
            actions = (
                await PortalAction.filter(active=True)
                .prefetch_related("model", "list_view", "detail_view")
                .order_by("sequence ASC")
                .all()
            )

            documents = {}
            for action in actions:
                # Use identifier as slug (remove 'portal_' prefix if present)
                slug = action.identifier
                if slug.startswith("portal_"):
                    slug = slug[7:]

                model_name = action.model.name if action.model else None
                if not model_name:
                    continue

                # Compose view inheritance the same way the backend app does. Portal
                # list/detail views are plain UiViews that other modules extend via
                # `inherited_view` (e.g. online_payment adds the "Pay Now" button to
                # invoice_portal_detail). Without this the base arch renders raw and
                # every inheriting contribution is silently dropped.
                list_view = await resolve_inheritance(action.list_view) if action.list_view else None
                detail_view = await resolve_inheritance(action.detail_view) if action.detail_view else None

                documents[slug] = {
                    "action": action,
                    "identifier": slug,
                    "name": action.name,
                    "model": model_name,
                    "global_filter": action.global_filter,
                    "icon": action.icon or "bi-file-text",
                    "sequence": action.sequence or 100,
                    "contact_field": action.contact_field or "contact",
                    "audience": action.audience,
                    "list_view": list_view,
                    "detail_view": detail_view,
                    "allowed_actions": action.allowed_actions or [],
                    "always_visible": action.always_visible,
                    "attention_filter": action.attention_filter or "",
                    "attention_label": action.attention_label or "",
                    "create_url": action.create_url or "",
                    "create_label": action.create_label or "",
                    "create_refusal": "",
                }

        # Whether THIS visitor may raise one is asked here, outside the elevated block and once
        # per page, because every surface reads this map: the sidebar, the home cards, the list
        # page's button and the module's own create route. A refused type then behaves exactly
        # like a read-only one — no button, and in the navigation only while it has something
        # in it — so a customer keeps their history without being offered a door that is shut.
        for config in documents.values():
            if not config["create_url"]:
                continue
            refusal = await self._portal_raise_refusal(config)
            if refusal:
                config["create_url"] = ""
                config["always_visible"] = False
                config["create_refusal"] = refusal

        return documents

    async def _portal_raise_refusal(self, doc_config: dict) -> str | None:
        """Why the signed-in visitor may not raise a new document of this type, or None.

        None here: a type that declares a `create_url` is open to every portal customer. A
        module that owns the type answers it for its own model and passes the rest on to
        `super()` — so a helpdesk that serves only customers with a support contract can say
        so, and the reason it returns is shown where the button would have been.
        """
        return None

    async def _get_portal_block(self, identifier: str):
        """Get a specific WebBlock by identifier."""
        env = env_ctx.get()
        WebBlock = get_model("WebBlock")
        return await WebBlock.filter(identifier=identifier).first()

    def _get_block_content(self, block) -> str:
        """Get content from a WebBlock (content is stored in DB during import)."""
        if not block or not block.content:
            return ""
        return block.content

    async def _composed_block_content(self, identifier: str) -> str:
        """A portal block's content with every installed module's extensions applied.

        A block that extends a portal page (`inherited_block`) is validated when it is saved — so
        reading the base's raw content here would accept an extension and then never draw it,
        with nothing raised anywhere. One composer for the website and the portal alike."""
        return await compose_web_block(identifier) or ""

    def _get_filter_q(self, filter_expr: str):
        """The document type's `global_filter` as a Q — read by the engine's Q-expression
        parser, the same closed grammar every other stored filter goes through. The string is
        stored data, so it is parsed, never executed."""
        if not filter_expr or not filter_expr.strip():
            return None
        return eval_q(filter_expr)  # server-authored: stored document-type config, not client input

    def _scoped_document_query(self, doc_config: dict, contact_ids: list | None):
        """The query behind one portal document type for this visitor.

        The document type's own filter plus the customer's commercial entity — the
        same two constraints the list page applies, so a count, an existence check
        and the list a customer eventually opens can never disagree. `contact_ids`
        is None for an internal user (no contact scoping).
        """
        ModelCls = get_model(doc_config["model"])
        filter_q = self._get_filter_q(doc_config["global_filter"])
        query = ModelCls.filter(filter_q) if filter_q else ModelCls.filter()

        if contact_ids:
            contact_field_name = doc_config.get("contact_field", "contact")
            query = query.filter(**{f"{contact_field_name}__in": self._audience_ids(doc_config, contact_ids)})

        return query

    @staticmethod
    def _audience_ids(doc_config: dict, contact_ids: list) -> list:
        """The contacts one document type is scoped to for this visitor: their whole company
        (`contact_ids`), or — on a page whose `audience` is Person — the visitor alone. A
        learner's My Learning lists their own enrollments, not every colleague's."""
        if doc_config.get("audience") != "Person":
            return contact_ids
        if not isinstance(contact_ids, PortalContactIds):
            # An override of _get_contact_ids_for_portal that returns a plain list has lost
            # who the visitor is; guessing would show them every colleague's records.
            raise InternalError(
                "_get_contact_ids_for_portal must return PortalContactIds (it carries the "
                "visitor) for a document type whose audience is Person."
            )
        return [contact_ids.person]

    # =========================================================================
    # Portal sections — the ONE declaration the menu and the home page read
    # =========================================================================

    async def portal_groups(self) -> list:
        """The menu's groups, in order: `{key, label, sequence}` each.

        A module whose sections belong to none of these appends its own group (the hosting
        module adds "Servers"), and its sections name it by `key`. A section naming a group
        nobody declared is refused when the page is built, rather than silently dropped."""
        return [
            {"key": "documents", "label": t("Documents"), "sequence": 10},
            {"key": "account", "label": t("Account"), "sequence": 90},
        ]

    async def portal_sections(self, visitor: dict) -> list:
        """Every section of the portal this visitor could open, as DATA — what they have of it.

        The sidebar and the home page are both drawn from this list, so the menu and the home
        cards cannot disagree about what a customer has: there is no second check to write.
        A module contributes by overriding this and appending to `super()`'s result. Each
        entry (`portal_section()` fills the defaults):

            key            stable id; a page names it as its `current_section` to light it
            group          a group key from `portal_groups()`
            label, icon    what the menu and the card show (a Bootstrap icon class)
            url            where it opens
            count          how many this visitor has — ONE query for the section, never one
                           per record
            count_label    the card's caption for that count (plural-aware)
            always_visible shown at zero too: a section the customer STARTS (raise a ticket)
                           or one that is about them rather than a list (their settings)
            attention      `[{label, url, note}]` — things waiting on this visitor (a quote to
                           accept, an invoice due); listed under "Needs your attention"
            sequence       order within its group

        `visitor` carries `user`, `contact_ids` (None for staff browsing the portal: no
        contact scoping) and `documents` (the document types, `_get_portal_documents`).
        """
        sections = []
        for slug, config in visitor["documents"].items():
            query = self._scoped_document_query(config, visitor["contact_ids"])
            count = await query.count()
            sections.append(portal_section(
                key=f"documents:{slug}",
                group="documents",
                label=config["name"],
                icon=config["icon"],
                url=f"/portal/{slug}",
                count=count,
                count_label=t_plural("{count} document", "{count} documents", count=count),
                # A type the customer can RAISE keeps its entry at zero: its "New" button lives
                # on the list page, and zero records is exactly a first-time customer's state.
                always_visible=bool(config["always_visible"] or config["create_url"]),
                attention=await self._document_attention(config, query) if count else [],
                sequence=config["sequence"],
            ))
        return sections

    async def _document_attention(self, config: dict, query) -> list:
        """The visitor's documents of this type that wait on them — the type's own
        `attention_filter` (a quote to accept, an invoice due), at most a handful: the home
        page points at them, and the list holds the rest."""
        expr = config.get("attention_filter")
        if not expr:
            return []
        records = await query.filter(self._get_filter_q(expr)).order_by("id DESC").limit(
            _ATTENTION_PER_SECTION).all()
        return [{
            "section": config["name"],
            "label": await record.get_display_name(),
            "url": f"/portal/{config['identifier']}/{record.id}",
            "note": config.get("attention_label") or "",
        } for record in records]

    async def _portal_navigation(self, portal_context: dict) -> dict:
        """The menu groups, the home cards and the attention list for one page — computed once,
        from `portal_sections`, so every surface that offers a section answers alike."""
        env = env_ctx.get()
        user = env.user
        if not user:
            # No one signed in, so nothing is theirs: an empty menu rather than everyone's.
            return {"portal_nav_groups": [], "portal_cards": [], "portal_attention": [],
                    "portal_has_anything": False}
        contact_ids = None
        if await self._is_portal_user(user):
            await user.fetch_related("contact")
            if user.contact:
                contact_ids = await self._get_contact_ids_for_portal(user.contact)
        documents = portal_context.get("portal_documents")
        if documents is None:
            documents = await self._get_portal_documents()
        visitor = {"user": user, "contact_ids": contact_ids, "documents": documents}

        groups = {g["key"]: {**g, "sections": []} for g in await self.portal_groups()}
        current = portal_context.get("current_section")
        current_template = portal_context.get("current_template")
        if not current and current_template:
            current = f"documents:{current_template['identifier']}"

        visible = []
        for section in await self.portal_sections(visitor):
            if section["group"] not in groups:
                raise InternalError(
                    "Portal section {key!r} names the group {group!r}, which no module declares "
                    "in portal_groups().".format(key=section["key"], group=section["group"]))  # i18n: diagnostic
            section["active"] = section["key"] == current
            if section_is_offered(section) or section["active"]:
                visible.append(section)
                groups[section["group"]]["sections"].append(section)
        for group in groups.values():
            group["sections"].sort(key=lambda s: (s["sequence"], s["label"]))
        nav_groups = sorted((g for g in groups.values() if g["sections"]),
                            key=lambda g: g["sequence"])
        cards = [s for g in nav_groups for s in g["sections"] if s["card"]]
        attention = [item for s in cards for item in s["attention"]]
        # The list is a summary of what waits, not the waiting records themselves: a customer with
        # twenty unpaid invoices must still see the rest of their home. A few are shown, and the
        # others behind one "Show N more" (each section's own list holds all of them).
        hidden = len(attention) - ATTENTION_SHOWN
        return {
            "portal_nav_groups": nav_groups,
            "portal_cards": cards,
            "portal_attention": attention,
            "portal_attention_shown": ATTENTION_SHOWN,
            "portal_attention_more": (t_plural("Show {count} more item", "Show {count} more items",
                                               count=hidden) if hidden > 0 else ""),
            # Something to show at all — a section with records, not merely one that is
            # always offered — or the home says plainly that there is nothing yet.
            "portal_has_anything": any(s["count"] for s in cards),
        }

    # =========================================================================
    # Portal Home
    # =========================================================================

    # =========================================================================
    # Authentication pages (public: login / logout / password recovery)
    # =========================================================================

    @route("/portal/logout", methods=["GET"], auth="public")
    async def portal_logout(self, request: Request):
        """Log the portal user out — on the server, through the one sign-out — and return to
        the single sign-in page."""
        from fullfinity.engine.api.auth import end_session

        response = RedirectResponse(url="/login", status_code=303)
        end_session(request, response)
        return response

    # NOTE: /forgot-password and /reset-password moved to CORE (core system WebPages +
    # PasswordReset/SetPassword islands in core components.js) so they work on any instance —
    # core emails /reset-password?token= links regardless of whether portal is installed.

    @route("/portal", methods=["GET"], auth="user", response_class=HTMLResponse)
    async def portal_home(self, request: Request):
        """Portal home page showing document counts."""
        env = env_ctx.get()
        user = env.user
        is_portal_user = await self._is_portal_user(user)

        await user.fetch_related("contact")
        if is_portal_user and not user.contact:
            raise AccessError("No contact linked to your account.")

        # The cards, the attention list and the menu are all `_portal_navigation`'s, built
        # once per page from the declared sections — this page adds nothing of its own.
        portal_context = {
            "user": user,
            "contact": user.contact,
            "is_portal_user": is_portal_user,
            "portal_documents": await self._get_portal_documents(),
            "current_template": None,
        }

        return await self._render_portal_page(request, "portal_home", portal_context)

    # =========================================================================
    # Search — every document type the visitor has, from the header's search box
    # =========================================================================

    @route("/portal/search", methods=["GET"], auth="user", response_class=HTMLResponse)
    async def portal_search(self, request: Request):
        """What the visitor's documents hold for the words typed — each type's own scope (the
        same query its list runs) narrowed by the model's declared search set, a few results
        per type with a link to the full list filtered the same way."""
        env = env_ctx.get()
        user = env.user
        await user.fetch_related("contact")
        is_portal_user = await self._is_portal_user(user)
        if is_portal_user and not user.contact:
            raise AccessError("No contact linked to your account.")
        contact_ids = (
            await self._get_contact_ids_for_portal(user.contact) if is_portal_user else None
        )
        text = (request.query_params.get("q") or "").strip()[:200]
        portal_documents = await self._get_portal_documents()
        results = []
        if text:
            for slug, config in sorted(portal_documents.items(), key=lambda kv: kv[1]["sequence"]):
                query = self._scoped_document_query(config, contact_ids).filter(
                    get_model(config["model"]).search_q(text))
                rows = await query.order_by("id DESC").limit(_SEARCH_PER_TYPE).all()
                if not rows:
                    continue
                results.append({
                    "name": config["name"],
                    "icon": config["icon"],
                    "all_url": f"/portal/{slug}?{urlencode({'search': text})}",
                    "items": [{"label": await r.get_display_name(), "url": f"/portal/{slug}/{r.id}"}
                              for r in rows],
                })
        portal_context = {
            "user": user,
            "contact": user.contact,
            "is_portal_user": is_portal_user,
            "portal_documents": portal_documents,
            "current_template": None,
            "current_section": "search",
            "portal_search_text": text,
            "search_results": results,
        }
        return await self._render_portal_page(request, "portal_search", portal_context)

    # =========================================================================
    # A page this visitor cannot open
    # =========================================================================

    async def render_not_available(self, request: Request) -> HTMLResponse:
        """"This page isn't available", inside the portal frame, with status 404.

        Asked by `render_not_found_page` (engine/web_page.py) when a navigation under /portal
        was refused — another account's record, a removed one, a dead link. The portal draws its
        own frame (header, menu) with or without the website app, so the visitor stays in the
        portal with a way home, instead of landing on a site-wide not-found page or, before
        that, a JSON body.

        A guest (a magic or payment link that no longer resolves) gets the frame without the
        menu and the link home, exactly as the link's own pages draw it.
        """
        from fullfinity.engine.middleware import get_param

        user = env_ctx.get().user
        guest_id = await get_param("default_guest_user_id")
        signed_in = bool(user) and str(user.id) != str(guest_id)
        portal_context = {
            "user": user if signed_in else None,
            "is_portal_user": signed_in and await self._is_portal_user(user),
            "current_template": None,
            "current_section": "not_available",
            # What the link pages set for a visitor with no account: no menu, no account menu.
            "is_public_access": not signed_in,
            "portal_documents": await self._get_portal_documents() if signed_in else {},
        }
        if signed_in:
            await user.fetch_related("contact")
            portal_context["contact"] = user.contact
        response = await self._render_portal_page(request, "portal_not_available", portal_context)
        response.status_code = 404
        return response

    # =========================================================================
    # Account / Profile
    # =========================================================================

    @route("/portal/account", methods=["GET"], auth="user", response_class=HTMLResponse)
    async def portal_account(self, request: Request):
        """Customer self-service profile page."""
        env = env_ctx.get()
        user = env.user
        await user.fetch_related("contact")
        if not user.contact:
            raise AccessError("No contact linked to your account.")

        is_portal_user = await self._is_portal_user(user)
        # This page states which zone "automatic" resolved to, so adopt the device's zone
        # BEFORE reading it — the shared page context would otherwise do it a step later and
        # the page would name the previous zone on the very visit that changed it.
        await user.adopt_device_timezone(request.cookies.get(TZ_COOKIE))

        portal_context = {
            "user": user,
            "contact": user.contact,
            "portal_documents": await self._get_portal_documents(),
            "is_portal_user": is_portal_user,
            "current_template": None,
            "current_section": "profile",
            "language_options": await self._account_language_options(),
            "current_language_id": user.language_id,
            "timezone_options": TIMEZONE_CHOICES,
            "timezone_auto": user.timezone_auto,
            "current_timezone": user.timezone,
        }
        return await self._render_portal_page(request, "portal_account", portal_context)

    async def _account_language_options(self):
        """The languages a customer can choose for their own account: every active one.

        Not narrowed to one website's offering: the account language also decides the
        emails we send and the documents we print, which no single site owns. A site that
        does not publish the chosen language simply falls back to the next answer it has.
        The endonym leads, because the person choosing may not read the current one.
        """
        with elevate():
            languages = await get_model("Language").filter(active=True).order_by("name ASC").all()
        return [
            {
                "id": lang.id,
                "label": (
                    f"{lang.native_name} ({lang.name})"
                    if lang.native_name and lang.native_name.strip() != lang.name
                    else lang.name
                ),
            }
            for lang in languages
        ]

    @route("/portal/account", methods=["POST"], auth="user")
    async def portal_account_save(self, request: Request):
        """Save editable profile fields onto the user's own linked contact."""
        env = env_ctx.get()
        user = env.user
        await user.fetch_related("contact")
        if not user.contact:
            raise AccessError("No contact linked to your account.")

        form = await request.form()
        editable = ["name", "phone", "street", "street2", "city", "zip"]
        vals = {f: form.get(f) for f in editable if form.get(f) is not None}
        # Portal users are write-restricted by record rule; this edits only the
        # caller's own contact, so elevate to perform the write.
        with elevate():
            await user.contact.update(**vals)

        # The account language lives on the USER (the contact may be a company's, shared
        # with colleagues). Blank means "automatic": follow the browser.
        if "language_id" in form:
            chosen = str(form.get("language_id") or "")
            allowed = {str(opt["id"]): opt["id"] for opt in await self._account_language_options()}
            if chosen == "" or chosen in allowed:
                language_id = allowed.get(chosen)
                if user.language_id != language_id:
                    with elevate():
                        await user.update(language=language_id)

        # The time zone lives on the USER too, and is always stored (emails and PDFs have no
        # browser to ask). Blank means "automatic": the stored zone follows the device they
        # sign in from (`User.reader_timezone`). A named zone is a choice and stops that.
        if "timezone" in form:
            chosen = str(form.get("timezone") or "")
            if chosen == "":
                if not user.timezone_auto:
                    with elevate():
                        await user.update(timezone_auto=True)
            elif chosen in TIMEZONE_CHOICES and (chosen != user.timezone or user.timezone_auto):
                with elevate():
                    await user.update(timezone=chosen, timezone_auto=False)
        return redirect_with_toast("/portal/account", t("Your details have been saved."))

    # =========================================================================
    # Document List
    # =========================================================================

    @route("/portal/{document_type}", methods=["GET"], auth="user", response_class=HTMLResponse)
    async def portal_document_list(self, request: Request, document_type: str):
        """List view for a document type."""
        env = env_ctx.get()
        user = env.user

        await user.fetch_related("contact")
        is_portal_user = await self._is_portal_user(user)
        if is_portal_user and not user.contact:
            raise AccessError("No contact linked to your account.")

        # Get all portal documents and find the requested one
        portal_documents = await self._get_portal_documents()
        if document_type not in portal_documents:
            raise MissingError(t("Document type '{document_type}' not found.", document_type=document_type))

        doc_config = portal_documents[document_type]
        model_name = doc_config["model"]

        # Parse query parameters
        search = request.query_params.get("search", "").strip()
        sort_by = self._resolve_sort_field(model_name, request.query_params.get("sort"))
        sort_dir = request.query_params.get("dir", "desc").lower()
        page = self._resolve_page(request.query_params.get("page"))
        per_page = 20

        # Fetch records — the type's own filter plus this customer's commercial entity
        contact_ids = None
        if is_portal_user and user.contact:
            contact_ids = await self._get_contact_ids_for_portal(user.contact)
        query = self._scoped_document_query(doc_config, contact_ids)

        # Apply search filter — the model's declared search set, the same answer the portal's
        # search box gives across every type.
        if search:
            query = query.filter(get_model(model_name).search_q(search))

        # Get total count before pagination
        total_count = await query.count()
        total_pages = (total_count + per_page - 1) // per_page

        # Apply sorting
        order_field = f"{sort_by} {'DESC' if sort_dir == 'desc' else 'ASC'}"
        query = query.order_by(order_field)

        # Apply pagination
        offset = (page - 1) * per_page
        query = query.offset(offset).limit(per_page)

        # Prefetch the relations the list view's columns reference (currency,
        # stage, …), derived from the view itself — no per-model field list.
        list_view = doc_config.get("list_view")
        if list_view:
            relations = self._view_relation_prefixes(model_name, list_view)
            if relations:
                query = query.prefetch_related(*relations)

        records = await query.all()

        # Render the list view if available
        view_data = None
        if list_view:
            view_data = await render_portal_list_view(list_view, records, model_name)

        portal_context = {
            "records": records,
            "view_data": view_data,
            "current_template": doc_config,
            "user": user,
            "contact": user.contact,
            "is_portal_user": is_portal_user,
            "portal_documents": portal_documents,
            # Pagination & search context
            "search": search,
            "sort_by": sort_by,
            "sort_dir": sort_dir,
            "page": page,
            "per_page": per_page,
            "total_count": total_count,
            "total_pages": total_pages,
        }

        return await self._render_portal_page(request, "portal_list", portal_context)

    # =========================================================================
    # Document Detail
    # =========================================================================

    @route("/portal/{document_type}/{record_id:int}", methods=["GET"], auth="user", response_class=HTMLResponse)
    async def portal_document_detail(self, request: Request, document_type: str, record_id: int):
        """Detail view for a specific document."""
        env = env_ctx.get()
        user = env.user

        await user.fetch_related("contact")
        is_portal_user = await self._is_portal_user(user)
        if is_portal_user and not user.contact:
            raise AccessError("No contact linked to your account.")

        # Get document config
        portal_documents = await self._get_portal_documents()
        if document_type not in portal_documents:
            raise MissingError(t("Document type '{document_type}' not found.", document_type=document_type))

        doc_config = portal_documents[document_type]
        model_name = doc_config["model"]

        # Fetch record with contact filter for portal users
        ModelCls = get_model(model_name)
        query = ModelCls.filter(id=record_id)

        contact_ids = None
        if is_portal_user and user.contact:
            contact_ids = await self._get_contact_ids_for_portal(user.contact)
            contact_field_name = doc_config.get("contact_field", "contact")
            query = query.filter(
                **{f"{contact_field_name}__in": self._audience_ids(doc_config, contact_ids)}
            )

        record, doc_data = await self._load_record_for_view(query, doc_config.get("detail_view"))
        if not record:
            raise AccessError("Document not found or access denied.")

        # Render the detail view if available
        detail_view = doc_config.get("detail_view")
        view_data = None
        lines_data = None
        if detail_view:
            view_data = await render_portal_detail_view(detail_view, record, doc_data, model_name)
            # Draw only the actions this caller may run — the routes refuse the rest anyway.
            view_data["actions"] = [
                action for action in view_data.get("actions") or []
                if not action.get("method")
                or await self._may_act_on_document(doc_config, record, action["method"])
            ]
            await self._drop_row_actions_caller_may_not_run(doc_config, record, view_data["arch"])
            # Find and render lines from the processed arch
            # List-field tables are rendered per-node within render_portal_detail_view
            # (generic: any number of O2M list fields), attached to each node.

        # Fetch messages for this document (visible to portal users)
        messages = await self._get_document_messages(model_name, record_id, is_portal_user, user.contact)

        portal_context = {
            "doc": record,
            "view_data": view_data,
            "lines_data": lines_data,
            "messages": messages,
            "current_template": doc_config,
            "user": user,
            "contact": user.contact,
            "is_portal_user": is_portal_user,
            "portal_documents": portal_documents,
        }

        return await self._render_portal_page(request, "portal_detail", portal_context)

    # =========================================================================
    # Document Actions
    # =========================================================================

    def _assert_portal_action_allowed(self, action_name: str, doc_config: dict) -> None:
        """Guard the generic portal action dispatch.

        Raises AccessError unless ``action_name`` is a public method explicitly
        listed in the document type's ``allowed_actions`` allowlist. Private
        (``_``-prefixed) names are always rejected.
        """
        if not action_name or action_name.startswith("_"):
            raise AccessError(t("Action '{action_name}' is not permitted from the portal.", action_name=action_name))
        allowed = doc_config.get("allowed_actions") or []
        if action_name not in allowed:
            raise AccessError(t("Action '{action_name}' is not permitted from the portal.", action_name=action_name))

    async def _may_act_on_document(self, doc_config: dict, record, action_name: str) -> bool:
        """May the signed-in caller run ``action_name`` on this document they can already see?

        Seeing a document and acting on it are separate questions once a portal user can reach
        documents that are not their own — a module that widens the portal's contact scope (to a
        whole account, say) answers here what each of those people may DO. The page asks it to
        decide which buttons to draw, and every signed-in action route asks it again before
        running anything, so a button that is not drawn is also refused.

        The base portal has no such widening: whoever sees a document may run its allow-listed
        actions. Extend this with ``super()`` and refuse; never grant what ``super()`` refused.
        """
        return True

    async def _drop_row_actions_caller_may_not_run(self, doc_config: dict, record, arch) -> None:
        """A lines table's row buttons each name the document action they belong to (`method`):
        keep only those the caller may run on this document, as for its own buttons."""
        allowed = {}
        pending = [arch]
        while pending:
            node = pending.pop()
            if isinstance(node, list):
                pending.extend(node)
                continue
            if not isinstance(node, dict):
                continue
            pending.extend(v for v in node.values() if isinstance(v, (list, dict)))
            lines_data = node.get("lines_data") if node.get("type") == "field" else None
            for row in (lines_data or {}).get("rows") or []:
                kept = []
                for action in row.get("actions") or []:
                    method = action.get("method")
                    if method and method not in allowed:
                        allowed[method] = await self._may_act_on_document(doc_config, record, method)
                    if not method or allowed[method]:
                        kept.append(action)
                row["actions"] = kept

    async def _refuse_unless_may_act(self, doc_config: dict, record, action_name: str) -> None:
        if not await self._may_act_on_document(doc_config, record, action_name):
            raise AccessError(t("You don't have permission to do that on this document."))

    def _offers_button(self, doc_config: dict, record, matches) -> bool:
        """Does the document type's detail view currently show this record a button for which
        ``matches(properties)`` holds?

        The detail view is the ONE declaration of what the portal offers on a document — the
        page draws exactly these buttons — so a route that acts on a button (sign, download a
        report) asks the same arch, re-evaluating each candidate's ``visible:`` against the
        record. The page and the route can then never disagree about what is on offer.

        ANY visible declaration offers it. A view may present one action twice on
        complementary conditions — the quote's Accept & Sign is the hero where there is no
        gateway and a secondary button beside Accept & Pay where there is one, because the
        arch has no conditional ``variant``. Answering from whichever declaration the walk
        reached first would then refuse an action the page was actively offering, on a
        traversal order no author can see.

        Fails closed: no detail view, or no such button, means it is not offered.
        """
        view = doc_config.get("detail_view")
        arch = view.arch if view else None
        if not arch:
            return False

        pending = list(arch) if isinstance(arch, list) else [arch]
        while pending:
            node = pending.pop()
            if isinstance(node, list):
                pending.extend(node)
                continue
            if not isinstance(node, dict):
                continue
            pending.extend(node.get("content") or [])
            properties = node.get("properties") or {}
            if node.get("type") == "actionButton" and matches(properties):
                if evaluate_node_visibility(properties.get("visible"), record):
                    return True
        return False

    def _signature_action_offered(self, doc_config: dict, record, confirm_method: str) -> bool:
        """Does this document currently offer signing into ``confirm_method``?

        Only a visible ``actionButton`` that IS a signature button (``modal: signature``) for
        that method counts. The route writes ``signed_by``/``signature`` and runs the method
        elevated, so a method that is merely allow-listed — a Pay or Reopen button, or none
        at all — must never be reachable through it.
        """
        return self._offers_button(
            doc_config,
            record,
            lambda props: props.get("method") == confirm_method and props.get("modal") == "signature",
        )

    async def _offered_report(self, doc_config: dict, record, report_identifier: str):
        """The ReportAction the portal offers for this document under ``report_identifier``.

        Two conditions, both required: the detail view shows this record a visible report
        button naming it (the portal's one declaration of its printable reports), and the
        report is bound to the document's own model — a report's data method runs against the
        record it is handed, so another model's report must never receive this one.
        """
        if not report_identifier or not self._offers_button(
            doc_config, record, lambda props: props.get("report") == report_identifier
        ):
            raise AccessError(t("This report is not available for this document."))

        # ReportAction is framework config, read like the rest of the portal's metadata.
        with elevate():
            report_action = (
                await get_model("ReportAction")
                .filter(identifier=report_identifier)
                .prefetch_related("model")
                .first()
            )
        if not report_action or not report_action.model or report_action.model.name != doc_config["model"]:
            raise AccessError(t("This report is not available for this document."))
        return report_action

    async def _resolve_user_document(self, document_type: str, record_id: int):
        """The signed-in caller's document: ``(doc_config, record, user)``.

        A portal user reaches only documents of their own organisation (the contact field
        the document type declares); an internal user reads through their own ACL.
        """
        env = env_ctx.get()
        user = env.user

        await user.fetch_related("contact")
        is_portal_user = await self._is_portal_user(user)
        if is_portal_user and not user.contact:
            raise AccessError(t("No contact linked to your account."))

        portal_documents = await self._get_portal_documents()
        if document_type not in portal_documents:
            raise MissingError(t("Document type '{document_type}' not found.", document_type=document_type))
        doc_config = portal_documents[document_type]

        query = get_model(doc_config["model"]).filter(id=record_id)
        if is_portal_user and user.contact:
            contact_ids = await self._get_contact_ids_for_portal(user.contact)
            contact_field_name = doc_config.get("contact_field", "contact")
            query = query.filter(
                **{f"{contact_field_name}__in": self._audience_ids(doc_config, contact_ids)}
            )

        record = await query.first()
        if not record:
            raise AccessError(t("Document not found."))
        return doc_config, record, user

    async def _resolve_access_document(self, token: str):
        """The ONE document an emailed access link names: ``(access, doc_config, record)``.

        The token is the whole authorisation — the visitor is usually anonymous — so it is
        validated (live, unexpired) and binds exactly its own model + record id. Nothing in
        the request can name another record: every token route takes its record from here.
        The record is read elevated because the token grants it and nothing else.
        """
        if not token:
            raise AccessError(t("Invalid or expired access link."))

        portal_documents = await self._get_portal_documents()
        with elevate():
            access = await get_model("PortalAccess").validate_token(token)
            if not access or not access.model or not access.record_id:
                raise AccessError(t("Invalid or expired access link."))

            doc_config = next(
                (config for config in portal_documents.values() if config["model"] == access.model), None
            )
            if not doc_config:
                raise MissingError(t("Document type not available in portal."))

            Document = get_model(doc_config["model"])
            record = await Document.filter(id=access.record_id).first()
            if not record:
                raise MissingError(t("Document not found."))
            await access.fetch_related("contact")
            # The link was sent to a customer FOR their document. If the document has been
            # reassigned since (another customer, another company), the old recipient's link
            # — live for up to 90 days, extended on every resend — must stop opening it.
            if access.contact is None:
                raise AccessError(t("Invalid or expired access link."))
            allowed = self._audience_ids(
                doc_config, await self._get_contact_ids_for_portal(access.contact)
            )
            contact_field = doc_config.get("contact_field", "contact")
            if not await Document.filter(
                id=record.id, **{f"{contact_field}__in": allowed}
            ).exists():
                raise AccessError(t("Invalid or expired access link."))
        return access, doc_config, record

    def _action_offered(self, doc_config: dict, record, action_name: str) -> bool:
        """Does the detail view currently show this record a plain (non-signature) button
        for ``action_name``? Signing has its own route, which writes the signature first."""
        return self._offers_button(
            doc_config,
            record,
            lambda props: props.get("method") == action_name and props.get("modal") != "signature",
        )

    async def _dispatch_document_action(self, doc_config: dict, record, action_name: str, ctx: dict | None = None):
        """Run an allow-listed portal action on an already-authorised record and shape its
        result for the PortalAction / PaymentButton islands (always JSON)."""
        # Safe-by-default dispatch: only methods explicitly allow-listed on the
        # PortalAction may be invoked, and never private (_-prefixed) ones.
        # This prevents the generic /action/<method> endpoint from silently
        # exposing every (possibly elevate()-ing) model method.
        self._assert_portal_action_allowed(action_name, doc_config)
        if not hasattr(record, action_name):
            raise MissingError(t("Action '{action_name}' not available.", action_name=action_name))

        # dynamic: action_name is the user-provided method name, validated above
        # against the document's allowed_actions allowlist.
        method = getattr(record.with_ctx(**ctx) if ctx else record, action_name)
        result = await method()
        return self._action_result_response(result)

    def _action_result_response(self, result):
        """The JSON an action's return value becomes.

        These action buttons are JS islands (PortalAction / PaymentButton) that submit via
        fetch and consume a JSON response — so ALWAYS return JSON. (There is no no-JS
        form-POST path to these buttons; a 303 redirect here would make fetch follow it into
        the target HTML page and the client's response.json() would throw.)
        """
        if isinstance(result, dict):
            result_type = result.get("type")

            # URL to navigate to (e.g., a hosted payment page) — client does
            # window.location = url.
            if result_type == "url":
                url = result.get("url")
                if url:
                    return JSONResponse({"type": "url", "url": url})

            # Payment selection - return JSON for frontend to handle
            if result_type == "payment_selection":
                return JSONResponse(result)

            # A gateway session handed back for the client to present. Nothing produces
            # this any more — a payment action returns the checkout page's URL, which
            # presents every gateway — but it stays reachable for a third-party module
            # that still answers the old way.
            if result_type == "payment_initiated":
                return JSONResponse(result)

            # Message-style results (notification / success / error / warning /
            # info — the same family the main app's actionResultHandler renders)
            # come back in the response so the client shows a toast. Synchronous
            # request/response, so no need to round-trip the WebSocket (that
            # channel is for async, server-initiated pushes).
            # `notify` is the shape the main app dispatches on, and a model action is
            # reached from BOTH surfaces — a form button and this portal route. Accepting
            # it here is what lets one method answer both without a second shape: it names
            # a colour (the action-result vocabulary) which maps onto the portal's level.
            _LEVEL_FOR_COLOR = {"green": "success", "red": "error", "orange": "warning", "blue": "info"}
            if result_type in ("notify", "notification", "success", "error", "warning", "info"):
                level = (
                    result_type
                    if result_type in ("success", "error", "warning", "info")
                    else (
                        result.get("level")
                        or _LEVEL_FOR_COLOR.get(result.get("color"))
                        or "info"
                    )
                )
                return JSONResponse(
                    {
                        "type": "notify",
                        "level": level,
                        "title": result.get("title"),
                        "message": result.get("message"),
                        # The toast IS the feedback, so don't reload by default
                        # (it would dismiss the toast). A success implies a
                        # completed mutation, so refresh after it's shown.
                        "reload": result.get("reload", level == "success"),
                    }
                )

        # Default: refresh the document to reflect any changes.
        return JSONResponse({"type": "reload"})

    async def _sign_document(
        self, doc_config: dict, record, request_body: Dict[str, Any], default_signer: str, done_url: str,
        ctx: dict | None = None,
    ):
        """Write the signature onto an already-authorised record and run its confirm method."""
        signed_by = request_body.get("signed_by") or default_signer
        signature_data = request_body.get("signature")  # Base64 signature image
        confirm_method = request_body.get("method", "action_confirm")  # Method to call after signing

        # The confirm method is client-supplied and runs under elevate() below,
        # so it must be on the document's allow-list (and never private).
        self._assert_portal_action_allowed(confirm_method, doc_config)

        # ...and the document must currently OFFER signing, judged by the very expression
        # that decided whether to draw the button. Which states may be signed in belongs to
        # the document's own view, not to this route — the portal serves every document
        # type. It used to hardcode ("Draft", "Quote") here: "Draft" is not a state a sale
        # order has at all, and "Sent" — where a quote lands the moment it is emailed — was
        # missing, so the button appeared on a Sent quote and this check then refused it.
        if not self._signature_action_offered(doc_config, record, confirm_method):
            raise UserError(t("This document cannot be signed in its current state."))

        update_data = {
            "signed_by": signed_by,
            "signed_on": utc_now(),
        }
        if signature_data:
            update_data["signature"] = signature_data

        # The portal RecordRule grants the contact read-only access (write_perm
        # is false), but the record was already authorised by the caller, so elevate the
        # signing write + confirm action. Without this the signature write fails the
        # portal ACL.
        result = None
        with elevate():
            await record.update(**update_data)

            # Call the confirm method (e.g., action_confirm, action_accept_and_pay).
            # The method name comes from view config, so it's a genuine dynamic
            # dispatch — kept as getattr with this note per the no-getattr rule.
            if confirm_method and hasattr(record, confirm_method):
                method = getattr(record.with_ctx(**ctx) if ctx else record, confirm_method)
                result = await method()

        # Handle method return value (may include payment redirect)
        if isinstance(result, dict):
            if result.get("type") == "url" and result.get("url"):
                return JSONResponse(content={"success": True, "redirect_url": result["url"]})
            # Payment selection - frontend will show provider modal
            if result.get("type") == "payment_selection":
                return JSONResponse(content={"success": True, "payment_selection": result})

        return JSONResponse(content={"success": True, "redirect": done_url})

    @route("/portal/{document_type}/{record_id:int}/action/{action_name}", methods=["POST"], auth="user")
    async def portal_document_action(self, request: Request, document_type: str, record_id: int, action_name: str):
        """Execute a document action (method call on the record)."""
        doc_config, record, _user = await self._resolve_user_document(document_type, record_id)
        await self._refuse_unless_may_act(doc_config, record, action_name)
        # The detail view must currently show this record a button for the action — the same
        # test the emailed link applies. Without it the allow-list alone decided, so a
        # customer could POST Accept & Pay on an expired quote whose button was hidden.
        if not self._action_offered(doc_config, record, action_name):
            raise AccessError(t("Action '{action_name}' is not permitted from the portal.", action_name=action_name))
        return await self._dispatch_document_action(doc_config, record, action_name)

    @route("/portal/{document_type}/{record_id:int}/report/{report_identifier}", methods=["GET"], auth="user")
    async def portal_document_report(
        self, request: Request, document_type: str, record_id: int, report_identifier: str
    ):
        """Download a PDF report for a document.

        Authorised in two steps — the caller's own document (`_resolve_user_document`) and a
        report the portal offers on it (`_offered_report`) — and then rendered elevated, as the
        emailed link's download is: a report reads its definition, the letterhead company and
        the records the document points at (products, taxes, terms), none of which a portal
        customer has an ACL on. Rendered as the customer, every portal PDF download failed."""
        doc_config, record, _user = await self._resolve_user_document(document_type, record_id)
        report_action = await self._offered_report(doc_config, record, report_identifier)
        with elevate():
            return await self._action_download_pdf(report_action, doc_config["model"], record)

    @route("/portal/{document_type}/{record_id:int}/sign/confirm", methods=["POST"], auth="user")
    async def portal_sign_confirm(
        self, request: Request, document_type: str, record_id: int, request_body: Dict[str, Any]
    ):
        """Confirm and sign the document."""
        doc_config, record, user = await self._resolve_user_document(document_type, record_id)
        await self._refuse_unless_may_act(
            doc_config, record, request_body.get("method", "action_confirm"))
        return await self._sign_document(
            doc_config,
            record,
            request_body,
            default_signer=user.contact.name if user.contact else "",
            done_url=f"/portal/{document_type}/{record_id}",
        )

    # -------------------------------------------------------------------------
    # The emailed document link: the same three actions, authorised by its token
    # -------------------------------------------------------------------------

    @route("/portal/access/{token}/action/{action_name}", methods=["POST"], auth="public")
    async def portal_access_action(self, request: Request, token: str, action_name: str):
        """Run a document action from the emailed link (no login).

        The token authorises its one document, so the action runs elevated — the visitor has
        no ACL of their own. That is why it is held to MORE than the signed-in route: besides
        the allow-list, the detail view must currently show this record a button for it.
        """
        _access, doc_config, record = await self._resolve_access_document(token)
        self._assert_portal_action_allowed(action_name, doc_config)
        if not self._action_offered(doc_config, record, action_name):
            raise AccessError(t("Action '{action_name}' is not permitted from the portal.", action_name=action_name))
        with elevate():
            return await self._dispatch_document_action(
                doc_config, record, action_name, ctx={"portal_return_path": f"/portal/access/{token}"}
            )

    @route("/portal/access/{token}/report/{report_identifier}", methods=["GET"], auth="public")
    async def portal_access_report(self, request: Request, token: str, report_identifier: str):
        """Download a report the emailed link's document offers (no login)."""
        _access, doc_config, record = await self._resolve_access_document(token)
        report_action = await self._offered_report(doc_config, record, report_identifier)
        with elevate():
            return await self._action_download_pdf(report_action, doc_config["model"], record)

    @route("/portal/access/{token}/sign/confirm", methods=["POST"], auth="public")
    async def portal_access_sign_confirm(self, request: Request, token: str, request_body: Dict[str, Any]):
        """Sign (accept) the emailed link's document (no login)."""
        access, doc_config, record = await self._resolve_access_document(token)
        return await self._sign_document(
            doc_config,
            record,
            request_body,
            default_signer=access.contact.name if access.contact else "",
            done_url=f"/portal/access/{token}",
            ctx={"portal_return_path": f"/portal/access/{token}"},
        )

    async def _action_download_pdf(self, report_action, model_name: str, record):
        """Generate and return the PDF of an already-authorised report (`_offered_report`)."""
        from fastapi.responses import Response

        content, filename, media_type = await generate_pdf_bytes(
            report_id=report_action.id,
            model=model_name,
            instance_ids=[record.id],
        )

        # Buffered response — the PDF is fully in memory. A StreamingResponse's body iterator is
        # consumed after the request transaction middleware's context exits, which cancels the
        # stream and returns an empty file; a plain Response emits the whole body.
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": content_disposition(filename, "attachment")},
        )

    # =========================================================================
    # Portal Messaging
    # =========================================================================

    @route("/portal/message", methods=["POST"], auth="user")
    async def portal_send_message(self, request: Request, request_body: Dict[str, Any]):
        """Send a message from the portal."""
        env = env_ctx.get()
        user = env.user

        await user.fetch_related("contact")
        is_portal_user = await self._is_portal_user(user)
        if is_portal_user and not user.contact:
            raise AccessError("No contact linked to your account.")

        model = request_body.get("model")
        document_id = request_body.get("document")
        message_content = request_body.get("message", "").strip()

        if not model or not document_id:
            raise UserError("Missing model or document ID.")

        if not message_content:
            raise UserError("Message cannot be empty.")

        # Verify the user has access to this document
        portal_documents = await self._get_portal_documents()
        doc_config = None
        for config in portal_documents.values():
            if config["model"] == model:
                doc_config = config
                break

        if not doc_config:
            raise AccessError("Document type not available in portal.")

        # Verify record exists and belongs to portal user's organization
        ModelCls = get_model(model)
        query = ModelCls.filter(id=document_id)

        if is_portal_user and user.contact:
            contact_ids = await self._get_contact_ids_for_portal(user.contact)
            contact_field_name = doc_config.get("contact_field", "contact")
            query = query.filter(
                **{f"{contact_field_name}__in": self._audience_ids(doc_config, contact_ids)}
            )

        record = await query.first()
        if not record:
            raise AccessError("Document not found.")

        # Create the message
        Message = get_model("Message")
        author = user.contact

        # No `from_email` — the `author` FK carries who wrote it; the field is reserved for an
        # explicit sender override on outbound mail (see EmailMessage.queue_email).
        message = (await Message.create(
            content=message_content,
            author=author,
            message_type="Message",
            model=model,
            document=document_id,
        ))[0]

        # Route the reply into the followers' badge / unread inbox / WS toast — otherwise a
        # bare Message.create never enters anyone's notification inbox (the collaboration quick-reply
        # path does this via create_message; the portal box has to do it explicitly).
        await message.notify_record_followers()

        return JSONResponse(status_code=201, content={"message": "Message sent successfully"})

    # =========================================================================
    # Payment Link Access (Public)
    # =========================================================================

    @route("/portal/{document_type}/{record_id:int}/pay", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def portal_payment_link_access(self, request: Request, document_type: str, record_id: int):
        """
        Public, read-only view of ONE document, authorised by a payment link's access token.

        The visitor is usually anonymous, so nothing here can lean on their ACL. The token is
        the whole authorisation, and it is bound strictly: the link's own document — its model
        AND its id — must be the document this URL names, and a link with no document opens
        nothing. Only then is that one record read, elevated, because the token grants exactly
        it and nothing else.
        """
        payment_token = request.query_params.get("payment_token") or ""
        if not payment_token:
            raise AccessError("Payment token is required.")

        portal_documents = await self._get_portal_documents()
        if document_type not in portal_documents:
            raise MissingError(t("Document type '{document_type}' not found.", document_type=document_type))
        doc_config = portal_documents[document_type]
        model_name = doc_config["model"]

        try:
            PaymentLink = get_model("PaymentLink")
        except ORMError:
            raise AccessError("Payment links not available.")

        with elevate():
            link = await PaymentLink.filter(access_token=payment_token).prefetch_related("contact").first()
            # Constant-time confirmation of the secret, on top of the lookup.
            if not link or not hmac.compare_digest(link.access_token or "", payment_token):
                raise AccessError("Invalid or expired payment link.")

            # Reading, not paying: a link used up by its payment still opens the document the
            # payer returns to (paying again through it is refused where payments start).
            opens, reason = await link.opens_document()
            if not opens:
                raise AccessError(reason)

            # The link's document, spelled the way the payment flow spells it: an invoice link
            # carries `financial_document`, any other document its model + id.
            if link.financial_document_id:
                link_model, link_record_id = "FinancialDocument", link.financial_document_id
            else:
                link_model, link_record_id = link.document_model, link.document_id
            if not link_model or not link_record_id or link_model != model_name or link_record_id != record_id:
                raise AccessError("Payment link does not match this document.")

            record, doc_data = await self._load_record_for_view(
                get_model(model_name).filter(id=record_id), doc_config.get("detail_view")
            )
            if not record:
                raise AccessError("Document not found.")

            await link.mark_accessed()

            detail_view = doc_config.get("detail_view")
            view_data = None
            if detail_view:
                view_data = await render_portal_detail_view(detail_view, record, doc_data, model_name)

        portal_context = {
            "doc": record,
            "view_data": view_data,
            "lines_data": None,
            "messages": [],  # the conversation is not part of what a payment link grants
            "current_template": doc_config,
            "contact": link.contact,
            "is_payment_link": True,
            "is_portal_user": True,
            "is_public_access": True,  # Read-only, no login
            "payment_link": link,  # Pass link for PaymentButton component
            "payment_token": payment_token,
            "portal_documents": {},  # Hide sidebar nav for public access
        }

        return await self._render_portal_page(request, "portal_detail", portal_context)

    # =========================================================================
    # Magic Link Access (Public)
    # =========================================================================

    @route("/portal/access/{token}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def portal_magic_link(self, request: Request, token: str):
        """Access ONE document via magic link token (no login required).

        The token names its document (model + id) and its contact; it is the only
        authorisation an anonymous visitor has, so the token's own record, the document it
        names and that contact's side of the conversation are read elevated — and nothing
        else is reachable from here.
        """
        # The same resolution every token route uses — one answer to "what may this link
        # open", including "is the document still this recipient's".
        access, doc_config, _record = await self._resolve_access_document(token)
        portal_documents = await self._get_portal_documents()

        with elevate():
            model_name = doc_config["model"]
            record, doc_data = await self._load_record_for_view(
                get_model(model_name).filter(id=access.record_id), doc_config.get("detail_view")
            )
            if not record:
                raise MissingError("Document not found.")

            detail_view = doc_config.get("detail_view")
            view_data = None
            if detail_view:
                view_data = await render_portal_detail_view(detail_view, record, doc_data, model_name)

            # Scoped to the token's contact, exactly as for a signed-in customer.
            messages = await self._get_document_messages(
                model_name, access.record_id, is_portal_user=True, contact=access.contact
            )

        portal_context = {
            "doc": record,
            "view_data": view_data,
            "lines_data": None,
            "messages": messages,
            "current_template": doc_config,
            "contact": access.contact,
            "is_magic_link": True,
            "is_portal_user": True,
            "portal_documents": portal_documents,
            # The token IS this visitor's authorisation: every action on the page posts
            # under it (see `_resolve_access_document`).
            "access_token": token,
            "portal_base": f"/portal/access/{token}",
        }

        return await self._render_portal_page(request, "portal_detail", portal_context)

    # =========================================================================
    # Template Rendering
    # =========================================================================

    async def _render_portal_page(self, request: Request, content_block_id: str, portal_context: dict) -> HTMLResponse:
        """
        Render a portal page by combining WebBlocks.

        Combines: macros + styles + layout (with content inside)
        """
        env = env_ctx.get()

        # Initialize parent controller attributes
        self._current_request = request
        self._draft_settings = None
        self._preview_theme_module_id = None
        self._preview_mode = False

        # Load required blocks
        styles_block = await self._get_portal_block("portal_styles")
        macros_block = await self._get_portal_block("portal_macros")
        layout_block = await self._get_portal_block("portal_layout")
        content_block = await self._get_portal_block(content_block_id)

        if not content_block:
            raise MissingError(t("Portal block '{content_block_id}' not found.", content_block_id=content_block_id))

        # Build Jinja environment (shared with the render smoke test — see build_portal_jinja_env)
        jinja_env = build_portal_jinja_env()

        # Load block content (from files or inline)
        styles_content = await self._composed_block_content("portal_styles") if styles_block else ""
        macros_content = await self._composed_block_content("portal_macros") if macros_block else ""
        layout_content = (await self._composed_block_content("portal_layout") if layout_block else "") or "{{ content }}"
        content_content = await self._composed_block_content(content_block_id)

        # Build render context with theme support
        request_context = await self._get_request_context(request, request.url.path.lstrip("/"))
        render_context = await self._build_portal_render_context(request_context)
        render_context.update(portal_context)
        render_context["now"] = utc_now()
        # The breadcrumb names the open document: its `name` where it has one, else its
        # display name (an invoice's is its number). It read `name` alone, so a document with
        # none — an invoice, a credit note — was called "Document".
        if portal_context.get("doc") is not None and "doc_label" not in portal_context:
            render_context["doc_label"] = await portal_context["doc"].get_display_name()

        # A visitor who came by a link (a quote emailed with its token, a payment link) has no
        # account here: no menu, no account menu, nothing but the one document.
        signed_in = not (portal_context.get("is_public_access") or portal_context.get("is_magic_link"))
        render_context["portal_signed_in"] = signed_in
        if signed_in:
            render_context.update(await self._portal_navigation(portal_context))
        # The frame around the portal is the SITE's choice (`portal_frame`): its own header and
        # footer, or the portal's compact app header with neither. Everything inside is the same.
        render_context["portal_app_frame"] = await self.portal_frame(render_context) == "App"
        if render_context["portal_app_frame"]:
            render_context["standalone"] = True
            # The compact header draws the modules' header controls (the shop's cart) itself,
            # and it renders before the page shell would otherwise resolve them.
            await self.resolve_navbar_actions(render_context)
            # Its brand, language picker, mode switch and account menu are the site header's own.
            render_context["portal_header_chrome"] = await self.portal_header_chrome(render_context)
        render_context["portal_help_url"] = await self.help_center_url()

        # Render content first (prepend macros for access)
        content_template_str = macros_content + "\n" + content_content
        content_template = jinja_env.from_string(content_template_str)
        rendered_content = content_template.render(**render_context)

        # Render layout with content
        # Already-rendered (and escaped) markup — printed as `{{ content }}` by the layout.
        render_context["content"] = Markup(rendered_content)
        layout_template_str = macros_content + "\n" + layout_content
        layout_template = jinja_env.from_string(layout_template_str)
        portal_html = layout_template.render(**render_context)

        # Add styles
        full_portal_html = styles_content + portal_html

        # Wrap in web_base_template for theme/nav/footer
        current_template = render_context.get("current_template")
        # This base template is rendered here rather than through `_render_page`, so the title
        # is asked of the same composer here: "Invoices | Portal | Site".
        # (`page` in this context is the list's page NUMBER, so the title asks of its own.)
        # A page a module adds to the menu (`current_section`) is named by its menu entry, under
        # its group: "Developer | App Store | Site". It was "Portal" on every one of them.
        entry = next(((group, item) for group in render_context.get("portal_nav_groups") or []
                      for item in group.get("sections") or []
                      if current_template is None and item.get("key") == portal_context.get("current_section")),
                     None)
        if current_template and current_template.get("name"):
            titled = self._create_dynamic_page(current_template["name"], section=t("Portal"))
        elif entry:
            group, item = entry
            section = group.get("label") if group.get("label") not in (None, "", item.get("label")) else t("Portal")
            # Both labels arrive translated: each module names its sections and groups with t().
            titled = self._create_dynamic_page(item["label"], section=section)
        else:
            titled = self._create_dynamic_page(t("Portal"))
        render_context["meta_title"] = self._page_title(titled, render_context)
        env = env_ctx.get()
        # The COMPOSED base template, through core's own accessor — not the raw WebBlock row.
        # Modules extend this block (`inherited_block`) to put their own markup in the shared
        # shell, and composition is what applies those extensions; reading `block.content`
        # returns core's copy with every contribution missing. That is what left the shop's
        # cart and wishlist icons in the portal header unstyled: the icons come from the
        # navbar actions, and the stylesheet that resets them is added to THIS block by
        # ecommerce's extension. Behaviour arrived, styling did not.
        base_template_content = await get_base_template()
        # Module-contributed navbar buttons (the shop's cart), for the built-in bar a portal
        # falls back to when the site has chosen no header style. Memoised on the context, so
        # this is the same string the chrome header above already rendered.
        await self.resolve_navbar_actions(render_context)
        base_template = jinja_env.from_string(base_template_content)
        html_content = base_template.render(rendered_blocks=[full_portal_html], **render_context)
        # Its islands' placeholders and script preloads, as every page drawn on this template.
        html_content = finish_public_page(html_content, render_context)

        # Templates translate explicitly via the {{ t('…') }} global (context["t"]).
        return await self._build_response(request, html_content, request_context)

    async def _build_portal_render_context(self, request_context: dict) -> dict:
        """The portal page's context: the SHARED one, plus what is genuinely portal-specific.

        Built by calling the same `_build_render_context` every other public surface uses.
        Through `self.`, not `super()`: every module's controller composes into one class per
        database, and only the front of that chain runs the whole thing — the website's theme,
        navigation, chosen header and footer and the site's languages, plus each module's own
        contribution (ecommerce appends its stylesheet there). Reached by `super()` from here,
        anything ordered before the portal in the chain would be skipped.

        What this replaces was a private copy of that work: its own theme resolution, its own
        nav build, its own language selection, its own header/footer render. Each divergence
        showed up as the portal missing something the rest of the site had — most recently
        the shop's cart and wishlist icons rendering unstyled in its header.

        Nothing here requires the website module: with it absent the chain ends at core's
        implementation, which returns the minimal chrome, exactly as it does for /login.
        """
        env = env_ctx.get()
        user = env.user
        request = request_context.get("request")
        # The shared builder reads this for the redirect and publication checks it applies to
        # every public address.
        self._current_request = request

        page = self._create_dynamic_page(
            name=t("Portal"),
            # The portal is per-customer private data behind a login (and the public
            # pay/access-token pages are one-off transactional views). None of it belongs in
            # a search index, so every portal page renders noindex.
            seo_noindex=True,
        )
        context = await self._build_render_context(page, [], request_context)

        # --- Portal-specific, and only what IS portal-specific -------------------------
        # `_surface` is stamped onto <body> as ff-surface-<name> and is what lets a boxed
        # theme treat this surface differently. It cannot come from the controller's `_name`:
        # the composed class carries one name for every surface it serves.
        context["_surface"] = "portal"
        context["request_context"] = request_context
        context["now"] = utc_now()

        # Free-edition attribution, matching what outbound email already does on this
        # licence. Opted in HERE, by the surface, for the same reason as `_surface`: the
        # portal and the customer's own website are served by ONE composed class, so nothing
        # read off `self` can distinguish them. The portal is OUR product UI shown to the
        # customer's clients; their website is their brand and is never stamped.
        context.update(await self.attribution_context())

        # A portal page is always behind a login, so the auth chrome is not conditional.
        context["is_authenticated"] = True
        user_data = env.user_data
        context["user_display_name"] = user_data.get("name", user.name if user else "")

        return context

    async def _build_nav_items_full(self, menu_items, render_context: dict) -> list:
        """Build navigation items with mega menu support."""
        if not menu_items:
            return []

        items = []
        for item in sorted(menu_items, key=lambda x: x.sequence):
            url = item.url
            if not url and item.page:
                await item.fetch_related("page")
                url = f"/{item.page.slug}" if item.page else "#"

            nav_item = {
                "label": item.label,
                "url": url or "#",
            }
            items.append(nav_item)

        return items

    # =========================================================================
    # Helpers
    # =========================================================================

    async def _is_portal_user(self, user) -> bool:
        """Check if user is a portal user."""
        await user.fetch_related("groups")
        group_ids = [g.identifier for g in (user.groups or [])]
        return "core_portal" in group_ids and "core_internal" not in group_ids

    async def _get_contact_ids_for_portal(self, contact) -> list:
        """
        Get all contact IDs that belong to the same commercial entity.

        For a Person contact with a parent Company:
          Returns [person_id, parent_company_id, sibling_ids...]
        For a Company contact (no parent):
          Returns [company_id, child_contact_ids...]
        """
        env = env_ctx.get()
        await contact.fetch_related("parent")

        if contact.parent:
            # Person under a company — get parent + all siblings
            parent_id = contact.parent.id
            with elevate():
                siblings = await get_model("Contact").filter(parent=parent_id).all()
            return PortalContactIds({contact.id, parent_id} | {s.id for s in siblings}, contact.id)
        else:
            # This IS a company (or standalone) — get self + all children
            with elevate():
                children = await get_model("Contact").filter(parent=contact.id).all()
            return PortalContactIds({contact.id} | {c.id for c in children}, contact.id)

    async def _load_record_for_view(self, query, detail_view):
        """Load AND serialize a record for a portal detail view.

        serialize() resolves each value the same way the backend does — but it
        (like getattr) only resolves a field whose ROOT relation is loaded as an
        object; computed fields then self-fetch their own deeper deps. So we
        prefetch the root relations the view's fields reference (derived from
        field metadata) and serialize over the view's fields.

        Returns (record, data): the record is kept for template "chrome" that
        reads relations as objects (doc.currency, doc.user); `data` holds the
        resolved field values. Driven by the view's fields — no per-model list.
        """
        from fullfinity.engine.utils import serialize

        fields = list(detail_view._collect_view_fields(detail_view.arch)) if detail_view and detail_view.arch else []
        # serialize() (like getattr) resolves a field's value only if its ROOT
        # relation is loaded as an object — computed fields then self-fetch their
        # own deeper deps (e.g. Contact.format_address fetches state/country). So
        # prefetch the root relations the view's fields reference (see
        # _view_relation_prefixes) — derived from the view, no per-model list.
        relations = self._view_relation_prefixes(query.model.__name__, detail_view)
        if relations:
            query = query.prefetch_related(*relations)
        record = await query.first()
        if not record:
            return None, {}
        # The view names `quantity`; formatting it needs `uom` (its unit) and
        # `uom__rounding` (its decimal places). Serializing only the view's fields left
        # both out, so a detail page printed "1.00" with no unit while its own list
        # printed "1 Unit" — the same value, formatted two ways.
        fields += sorted(formatting_dependency_paths(query.model.__name__, fields) - set(fields))
        data = await serialize(record, fields=fields)
        return record, data

    # Columns every table carries. Kept to what QuerySet.order_by accepts for a name it
    # cannot find among the model's fields, so anything resolved here is certain to be
    # accepted by it.
    _IMPLICIT_SORT_COLUMNS = frozenset({"id", "created_at", "updated_at", "active"})
    # A collection has no single value to order a row by.
    _UNSORTABLE_FIELD_TYPES = frozenset({"ManyToMany", "OneToMany"})

    def _is_sortable(self, model_name: str, field_name: str) -> bool:
        """Whether this column can be ordered on — a real, stored, single value."""
        env = env_ctx.get()
        candidate = (field_name or "").strip()
        # A space would be read as "field DIRECTION" and a comma as a second column;
        # neither belongs in a name arriving as one query parameter.
        if not candidate or " " in candidate or "," in candidate:
            return False
        if candidate in self._IMPLICIT_SORT_COLUMNS:
            return True
        info = env.model_registry.get(model_name, {}).get("fields", {}).get(candidate)
        if not info:
            return False
        if info.get("type") in self._UNSORTABLE_FIELD_TYPES:
            return False
        # Computed/derived fields have no column to sort on.
        return bool(info.get("store", True))

    def _resolve_page(self, requested) -> int:
        """A page number from the query string, or 1."""
        return bounded_int(requested, default=1)

    def _resolve_sort_field(self, model_name: str, requested: str, default: str = "created_date") -> str:
        """A sort column the query can actually use.

        `requested` arrives from the query string, so it is whatever the visitor typed.
        Handing it to `order_by()` unchecked turns a mistyped link into an error whose text
        names the model class and lists ten of its field names — a developer diagnostic,
        shown to a customer. Resolving it here means an unusable sort quietly falls back
        instead, and the RESOLVED value is what the page is told, so the sort controls
        report the order actually applied rather than the one that was asked for.

        Falls through requested -> default -> id, so the result is always orderable even if
        a caller's default names something this model does not have.
        """
        for candidate in (requested, default, "id"):
            if self._is_sortable(model_name, candidate):
                return candidate
        return "id"

    def _view_relation_prefixes(self, model_name: str, view) -> set:
        """Relations to prefetch as objects so a portal view renders correctly.

        Derived from the view's own fields (not a per-model list): each field,
        plus its related_field / currency_field / prefix_field / suffix_field
        deps, resolved to the leading relation prefix. serialize()/getattr only
        resolve a value once its ROOT relation is loaded, so prefetching these is
        what makes the render work for ANY model — currency, stage, or otherwise.
        """
        env = env_ctx.get()
        fields = list(view._collect_view_fields(view.arch)) if view and view.arch else []
        model_fields = env.model_registry.get(model_name, {}).get("fields", {})
        candidate_paths = set()
        for name in fields:
            candidate_paths.add(name)
            related = (model_fields.get(name) or {}).get("related_field")
            if isinstance(related, str) and related:
                candidate_paths.add(related)
        candidate_paths |= formatting_dependency_paths(model_name, fields)
        # `currency` is CHROME, not a view field: the list template formats every monetary
        # cell with `row.record.currency` and the pay button reads `doc.currency.name`,
        # both unconditionally. Deriving it from the columns alone means a Monetary field
        # that omits `currency_field` — or a currency read the view never mentions — raises
        # RelationshipError mid-render and takes the whole page down. Cheap to always ask
        # for (one join on a model that has one) and it is what the templates actually do.
        if "currency" in model_fields:
            candidate_paths.add("currency")
        return collect_relation_prefixes(model_name, candidate_paths)

    def _find_lines_node(self, arch) -> dict | None:
        """
        Recursively find a field with widget: List in the processed arch.

        Returns the first List field found, or None.
        """
        if isinstance(arch, dict):
            if arch.get("type") == "field" and arch.get("widget") == "List":
                return arch
            # Check content for nested nodes
            for child in arch.get("content", []):
                result = self._find_lines_node(child)
                if result:
                    return result
        elif isinstance(arch, list):
            for item in arch:
                result = self._find_lines_node(item)
                if result:
                    return result
        return None

    async def _get_document_messages(self, model: str, document_id: int, is_portal_user: bool, contact=None) -> list:
        """
        Fetch the conversation shown on a portal document.

        The portal carries ONLY real messages. Field-change logs ("Payment Terms: None →
        Immediate Payment", "Record Created") are an internal audit trail, and a Note is
        internal by definition — neither is something the customer wrote or was written to,
        and both read as noise in a thread whose whole purpose is the exchange with them.
        That holds for an internal user too: signing in to the backend and opening a portal
        page shows what the CUSTOMER sees, not a second message history — which is how the audit
        trail (and, worse, internal notes) ended up on this page.

        Portal and magic-link users are additionally scoped to the messages they sent or
        were sent.
        """
        Message = get_model("Message")

        filter_q = Q(model=model, document=document_id, message_type="Message")
        if is_portal_user and contact:
            # Portal users only see messages they sent or were sent to them
            filter_q &= Q(contacts__in=[contact]) | Q(author=contact)

        # Order by created date descending (newest first)
        query = Message.filter(filter_q).order_by("created_date DESC").limit(50)

        # Prefetch author
        messages = await query.prefetch_related("author").all()

        return messages
