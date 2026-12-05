# SPDX-License-Identifier: Apache-2.0
"""
WebControllerWebsite - Extends WebController with theme support.

This controller inherits from WebController (core module) and adds:
- Multi-website domain routing
- Theme CSS/JS injection (from Website model)
- Section schema-based rendering
- Theme CSS variables
- Real-time preview with draft settings (via URL param)
"""

import json
import os

from fullfinity.engine.module_registry import stamped_asset_url
from datetime import datetime

from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment
from markupsafe import Markup
from jinja2.defaults import DEFAULT_FILTERS, DEFAULT_TESTS

from fullfinity.engine.base import (
    Q,
    any_company,
    attachment_bytes,
    env_ctx,
    get_model,
    get_request_ctx,
    language_ctx,
)
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.logging import logger
from fullfinity.engine.models import elevate
from fullfinity.engine.context import format_locale_ctx, reader_timezone_ctx
from fullfinity.engine.locale_format import (
    TZ_COOKIE,
    accept_language_tags,
    formatting_locale,
    number_locale_for,
    resolve_timezone,
)
from fullfinity.engine.theme_templates import active_theme_module
from fullfinity.modules.website._seo import automatic_page_title
from fullfinity.engine.jinja_filters import (
    untrusted_environment,
    date_filter_default,
    create_translate_function,
    install_translation_global,
    load_translations_for_language,
    match_accept_language,
)


# Jinja2 environment for rendering templates. The `t` global is the floor: the live page
# render puts a language-bound translator in the render CONTEXT (which shadows it), but a
# context that never got one — a preview, a showcase — must still resolve `{{ t('…') }}`.

# A redirect rule is a record the user can edit, deactivate and delete, so the server has to
# stay the only thing that decides whether it applies. A 301 with no cache directive is
# cacheable by heuristic and browsers keep it indefinitely — which made deactivating a rule
# impossible to observe for anyone who had already followed it once: the rule outlived its own
# record with no way to reach those browsers. The status code still says what the move MEANS
# (301 permanent for search engines, so link equity carries), while `no-store` keeps every
# visitor asking us each time.
REDIRECT_CACHE_HEADERS = {"Cache-Control": "no-store, max-age=0", "Vary": "Cookie"}

# Compiled template cache: content hash → compiled Template object.
# Jinja2 Template objects are immutable and thread-safe for rendering.
# Keyed by content hash so changes auto-invalidate (new content = new hash).


from fullfinity.modules.website._template_macros import compile_template
from fullfinity.modules.website._settings_safety import safe_link_settings
from fullfinity.modules.website._section_data import _resolve_dotted_callable
from fullfinity.engine.utils import utc_now
from fullfinity.engine.module_registry import framework_script_tags


def content_setting_keys(schema) -> set:
    """Setting ids a section declares as CONTENT — words a reader sees — via `content: true`.

    Everything else in a schema is configuration: a layout, a toggle, a colour, a count. The
    distinction exists because the two want opposite treatment when a page leaves them unset.

    A configuration default is an ANSWER on the section's behalf: the page did not choose a
    density, so the section's choice stands, and that is right forever.

    A content default is one page's WORDS. Inherited at render time it walks: `/industries`
    opened with "The principles we build by." — the about page's line — because the industries
    index set no heading, and `/try` carried "From apply to earning, in four steps." above its
    three steps, borrowed from the partner program. Nothing raised; both were found by a person
    recognising copy from another page. So a content default is STARTER COPY, seeded onto the
    page when the section is added (see `create_from_template`, and the builder, which does the
    same), and never a render-time fallback: unset content renders as unset.

    Descends `repeater` fields, where a card's title and body live.
    """
    keys = set()
    for entry in schema or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("content") and entry.get("id"):
            keys.add(entry["id"])
        if entry.get("type") == "repeater":
            keys |= content_setting_keys(entry.get("fields") or entry.get("schema"))
    return keys


def merge_section_settings(template_record, saved_settings=None, draft=None) -> dict:
    """What a section, header or footer is rendered with, lowest precedence first.

    The template's declared `schema` defaults come FIRST, and nothing else materialises
    them: `default_settings` is what a template ships and `saved_settings` is what the site
    has changed. Without this, a setting whose only default lives in its schema was simply
    absent at render — `settings.sticky` was undefined on all four shipped headers even though
    every one declares `default: true`, so no site ever got the sticky header its settings form
    showed as ticked, and no bug report could describe it as anything but "the toggle does
    nothing".

    Both default layers are then stripped of anything the schema marks `content: true`, which
    is what stops one page's copy appearing on another (see `content_setting_keys`). A page's
    own stored value always wins, so seeded starter copy is unaffected.
    """
    schema = template_record.schema or []
    settings = {
        entry["id"]: entry["default"]
        for entry in schema
        if isinstance(entry, dict) and "id" in entry and "default" in entry
    }
    settings.update(template_record.default_settings or {})
    for key in content_setting_keys(schema):
        settings.pop(key, None)
    settings.update(saved_settings or {})
    settings.update(draft or {})
    # Links last, over every layer: a stored value, a draft and a shipped default all reach
    # an `href` the same way. See `_settings_safety`.
    return safe_link_settings(schema, settings)


def collect_faq_entries(settings, render_context):
    """Add a FAQ section's questions to the page's FAQPage entries — in the words the visitor
    sees. The section shows `t(question)`/`t(answer)`, translated by the render's own translator
    (the visitor's language) when it has one; structured data that disagreed with the visible
    text is mismatched markup, so the same translator is used here."""
    from fullfinity.engine.i18n import t as runtime_t

    translate = render_context.get("t") if callable(render_context.get("t")) else runtime_t
    for item in settings.get("questions") or []:
        if not isinstance(item, dict):
            continue
        question, answer = (item.get("question") or "").strip(), (item.get("answer") or "").strip()
        if question and answer:
            render_context.setdefault("faq_entries", []).append(
                {"question": translate(question), "answer": translate(answer)})


def faq_schema(entries):
    """The page's FAQPage structured data (schema.org), or None — one block from every FAQ section."""
    if not entries:
        return None
    return {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
        {"@type": "Question", "name": entry["question"],
         "acceptedAnswer": {"@type": "Answer", "text": entry["answer"]}} for entry in entries]}


def resolve_chrome_settings(template_record, saved_settings=None, draft=None) -> dict:
    """Chrome's spelling of `merge_section_settings` — kept as the name the header and footer
    paths call, since a header is configured per SITE rather than per page."""
    return merge_section_settings(template_record, saved_settings, draft)


def canonical_url_for(declared, base, path, page_param=None, language=None, noindex=False):
    """The one canonical URL a public page declares, absolute, or None.

    Every page needs one: without it the same page answers at its bare path, with tracking
    parameters, with a sort order, and search engines split its ranking between them. It used
    to be declared only by the routes that remembered to (shop listings, products, forum
    topics), so the ordinary content pages of the site had none.

    - `declared` — a canonical the page or route chose. It wins; a relative one is made
      absolute, because a canonical is read off-site where a bare path means nothing.
    - Otherwise the page's own path, keeping only the two parameters that change WHICH page
      this is: `page` past the first (page 2 of the blog is a different page from page 1,
      and pointing it at page 1 tells the engine to drop it) and `lang` when the visitor
      reached a language through it (it is the URL each hreflang alternate names, so a
      translation canonicalising to the default language would be dropped as a duplicate).
      Everything else — sorting, filters, search, campaign tags — collapses onto it.
    - A noindex page declares none: "do not index this" and "index this URL" disagree.
    """
    from urllib.parse import urlencode

    if declared:
        if declared.startswith("/") and not declared.startswith("//") and base:
            return f"{base}{declared}"
        return declared
    if noindex or not base:
        return None
    kept = []
    if page_param and str(page_param).isdigit() and int(page_param) > 1:
        kept.append(("page", int(page_param)))
    if language:
        kept.append(("lang", language))
    query = urlencode(kept)
    return f"{base}{path or '/'}" + (f"?{query}" if query else "")


class _DraftLayoutEntry:
    """
    Lightweight object to represent a draft section that hasn't been saved yet.
    Mimics the interface of WebsitePageSection for rendering purposes.
    """

    def __init__(self, id, name, template_identifier, settings_data, order):
        self.id = id
        self.name = name
        self.template_identifier = template_identifier
        self.settings_data = settings_data
        self.order = order
        self.block = None  # No block reference for draft sections


class WebControllerWebsite(Controller):
    """
    Extends WebController with theme and section support.

    Overrides:
    - root: Serve homepage based on domain routing
    - _get_page: Route to correct website based on domain/query param
    - _get_layout_entries: Prefetch section with layout entries
    - _build_render_context: Inject theme assets from website
    - _render_block: Handle WebsiteSection with schema-based settings

    Multi-website routing priority:
    1. ?website=identifier query param (for dev/preview)
    2. Match Host header to a Website domain — primary or alias, `www` and the bare domain
       treated as one another's counterpart
    3. Nothing claimed the host — the only site if there is one, else the default site
       with a warning (see `_fallback_website`)

    Resolution runs across companies (it is what DECIDES the company) and then pins the
    request to the site's own company, so everything downstream reads and writes as the
    company that owns the site rather than as the visitor's account.
    """

    __inherit__ = "web"

    # Store current request for use in _get_page
    _current_request: Request = None
    # Store draft settings for preview mode (key: layout_entry_id, value: settings dict)
    _draft_settings: dict = None
    # Store preview theme module ID for theme preview
    _preview_theme_module_id: str = None
    # Store preview mode flag (allows viewing unpublished pages)
    _preview_mode: bool = False
    # The request the preview state above was parsed for, so a second call within the
    # same request is a no-op rather than a second cache round-trip. Holding the object
    # (not its id) is what makes `is` safe: a freed request could see its address reused.
    _preview_state_request: Request = None
    # The resolved site, and the request it was resolved for. Same `is` discipline and the
    # same reason: several handlers ask for the website during one render, and a memo keyed
    # on anything looser would serve one visitor's site to the next.
    _resolved_website = None
    _resolved_website_request: Request = None
    # Hosts already reported as unclaimed, created lazily PER INSTANCE (see the guard in
    # `_fallback_website`). It has to be per instance — which here means per request —
    # rather than a mutable class attribute: a shared set would silence the warning
    # process-wide after the first occurrence, so a misrouted domain would be reported once
    # on one worker and never again.
    _unmatched_hosts_logged: set = None

    async def _load_preview_draft(self, request: Request):
        """Load the page builder's live-preview OVERLAY — theme, brand, chrome, sections.

        Called automatically by `_build_render_context`, so **any** controller composed
        into `web` gets live preview for free: a third-party module that adds its own
        server-rendered pages (a forum, a directory, a jobs board) needs no preview code
        at all, and cannot get the ordering wrong.

        It has to be automatic. A draft carries the theme (`_theme`), the brand
        (`_brand`) and the chrome templates (`_header*`/`_footer*`) as well as
        per-section settings, and the first three are consumed while the render context
        is built — so a route that loaded the draft afterwards showed edited sections on
        a saved theme, and one that never loaded it showed the saved site. Both looked
        like a working preview until you changed a colour. Opting in was the bug.

        Deliberately does NOT touch `_preview_mode`: that flag relaxes publication
        checks (draft posts, unpublished pages), which is a content-visibility decision
        each route owns — see `_load_preview_state`.

        Idempotent per request, and reset on a new one. The router builds a fresh controller
        per request today (`_register_route`'s handler constructs one), so the reset is
        belt-and-braces rather than the thing standing between two visitors — but it is kept
        deliberately: what it guards against is a stale draft rendering into someone else's
        page, and that is not a failure worth making conditional on a lifecycle detail this
        file does not own.
        """
        if self._preview_state_request is request or request is None:
            return

        self._preview_state_request = request
        self._draft_settings = None
        self._preview_theme_module_id = None
        # Reset here, where every request passes, even though only `_load_preview_state`
        # ever sets it: left standing from a previous request it would serve unpublished
        # records to whoever asked next.
        self._preview_mode = False

        preview = request.query_params.get("preview")
        preview_token = request.query_params.get("preview_token")
        preview_theme = request.query_params.get("preview_theme")
        if not ((preview and preview_token) or preview_theme):
            return

        # The overlay REPLACES what the page renders — section settings, whole new sections
        # from any template, the brand, the chrome — and section templates print settings
        # as markup. So it is granted to whoever edits the site, exactly like
        # `_preview_mode`. Honoured for anyone, a link on the customer's own domain carried
        # attacker-chosen HTML and script to whoever opened it. A visitor without the right
        # sees the saved site, as if the parameters were absent.
        if not await self._may_see_unpublished():
            return

        # The builder stores the draft server-side and passes only its token. (A base64
        # draft in the URL used to be accepted as well — content chosen entirely by whoever
        # wrote the link. Nothing sends it, and it is not read.)
        if preview and preview_token:
            try:
                Website = get_model("Website")
                self._draft_settings = await Website.get_preview_draft(preview_token)
            except Exception:
                # An expired or unknown token shows the saved state.
                pass

        # Usage: /?preview_theme=website_obsidian_theme (the theme gallery's Preview link)
        self._preview_theme_module_id = preview_theme

    async def _load_preview_state(self, request: Request):
        """Load the preview overlay AND open this route's unpublished content to it.

        The overlay half is automatic (see `_load_preview_draft`); what this adds is
        `_preview_mode`, which lets the route serve records the public may not see — a
        draft blog post, an unpublished page. That is why it stays opt-in: a public
        surface must not start honouring `?preview=1` merely by being chromed.

        Call it from a route whose records are edited in the builder, before building
        the render context. A route with nothing unpublished to reveal needs nothing.
        """
        await self._load_preview_draft(request)
        if request is None or not request.query_params.get("preview"):
            return
        # Preview mode serves what the public may NOT see — an unpublished page, a draft
        # post — so it is granted to whoever edits the site, not to whoever types
        # `?preview=1`. Without this the flag was self-service: anyone could append it to
        # any URL and read every unpublished record the route would otherwise withhold,
        # which also made "unpublish" meaningless as a way to take something down.
        if await self._may_see_unpublished():
            self._preview_mode = True

    @route("/__404__", methods=["GET"], auth="public")
    async def not_found_page_builder_preview(self, request: Request):
        """Render the 404 page at its builder sentinel slug.

        Every template page needs one: the builder previews a page at its own path, and this
        page has none — it is what answers when a path has no page. Without this route the
        builder would preview the 404 page as, of all things, a 404.

        Answered with 200 because this is the page being EDITED, not a missing page.
        """
        html = await self.render_not_found(request)
        if not html:
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="No website")
        return HTMLResponse(html)

    @route("/website/language", methods=["POST"], auth="public")
    async def set_website_language(self, request: Request):
        """The header language switcher: remember the reader's choice.

        Always on this browser (the `website_language` cookie). For someone signed in, also
        on their own account — it is their language, so it should follow them to their other
        devices, the emails we send them and the back office, not stay behind in one browser.
        An explicit pick, which is why the switcher calls this rather than relying on `?lang=`:
        following a `?lang=` link from a search result is not a decision to change an account.
        """
        from fastapi.responses import JSONResponse

        try:
            payload = await request.json()
        except Exception:
            payload = {}
        code = str(payload.get("code") or "")[:10]

        Language = get_model("Language")
        with elevate():
            website = await self._get_website_for_request(request)
            offered = await Language.filter(active=True, code=code).first()
            if offered and website is not None:
                await website.fetch_related("languages")
                site_codes = {lang.code for lang in (website.languages or []) if lang.active}
                if site_codes and code not in site_codes:
                    offered = None
        if not offered:
            return JSONResponse({"ok": False}, status_code=400)

        saved_to_account = False
        env = env_ctx.get()
        if env.user and await self._is_signed_in():
            with elevate():
                user = await get_model("User").filter(id=env.user.id).first()
                if user and user.identifier != "core_guest_user":
                    if user.language_id != offered.id:
                        await user.update(language=offered.id)
                    saved_to_account = True

        response = JSONResponse({"ok": True, "saved_to_account": saved_to_account})
        response.set_cookie("website_language", code, max_age=60 * 60 * 24 * 365, samesite="lax", path="/")
        return response

    # Set while the site's own 404 page is being drawn. Its render goes through the same
    # context builder as every page, and that builder now asks two questions ABOUT THE PATH:
    # is this address redirected, and is the page behind it published. Both are already
    # answered — one of them is why we are drawing a 404 at all — and asking again on the way
    # down raised a second 404 inside the handler for the first, which fell through to the
    # standalone page. So the 404 render answers "not applicable" to both.
    _rendering_not_found: bool = False

    async def render_not_found(self, request: Request):
        """This site's own 404 page, or None when there is no site to draw one for.

        A visitor who mistypes a URL has not left the website, so they should not be handed a
        page from somewhere else: the site's header, footer, type and colours are what say
        "you are still here, try again". The standalone `static/404.html` stays as the
        last-resort answer — it is what a request gets when the website module is absent, no
        site matches the host, or the failure happened before any of that could be resolved.

        The page it renders is an ordinary editable one (`page_type` "404"), so an owner can
        put a search box or their best posts around the message, and it is previewed in the
        builder like every other template page.
        """
        website = await self._get_website_for_request(request)
        if website is None:
            return None
        self._current_request = request
        page = self._create_dynamic_page(
            website=website,
            name="Page Not Found",
            # A 404 must never be indexed: the crawler is being told this address is not a
            # page, and a soft 404 in the index outranks that.
            seo_noindex=True,
        )
        self._rendering_not_found = True
        try:
            # Elevated, like every other public page render: composing a page reads the
            # site's own configuration — the template-page registry, the theme, the chrome —
            # and a visitor has no read access to any of it. Without this the 404 page could
            # only ever be drawn for a logged-in member of staff, which is the one audience
            # that does not need it.
            with elevate():
                request_context = await self._get_request_context(
                    request, request.url.path.lstrip("/")
                )
                render_context = await self._build_render_context(page, [], request_context)
                return await self._render_template_page(
                    request, "404", website, page, render_context
                )
        finally:
            # This must not outlive the render — left standing it would disable both gates
            # for whoever the instance served next. The router builds a controller per
            # request, so that cannot happen today; the reset stays because the cost of
            # being wrong about it is serving unpublished content to a visitor.
            self._rendering_not_found = False

    async def _assert_not_redirected(self, request: Request):
        """Honour a redirect on a path an APP serves, not just one the website serves.

        `_check_redirect` was reachable from exactly one place — the website's catch-all — so
        a redirect worked for an ordinary page and was silently ignored for every path owned
        by an app: `/blog`, `/shop`, `/cart`, an event, a course, a product. Someone moving
        their blog got a rule that matched, saved and did nothing.

        The matching is the same call; only the disposition differs. The catch-all can return
        a response because it checks before it has a page (a redirect must outrank a 404).
        Here there is already a page being rendered, so the redirect is raised — a 301/302
        carrying a Location header, which is what a redirect is.
        """
        from fastapi import HTTPException

        if self._preview_mode or self._rendering_not_found or request is None:
            return
        response = await self._check_redirect(request, request.url.path)
        if response is None:
            return
        raise HTTPException(
            status_code=response.status_code,
            detail="Moved",
            headers={"Location": response.headers["location"], **REDIRECT_CACHE_HEADERS},
        )

    async def _may_see_unpublished(self) -> bool:
        """May this request be shown website content that is not published?

        The question is EDITING THE SITE, which is what the website module's own groups say.
        Being an internal user is a different thing — it distinguishes an employee from a
        portal contact, and every employee is one whether or not the website is any of their
        business. (The admin toolbar keys on that other question deliberately: it asks who
        gets a toolbar at all, not who may read a page that has been taken down.)
        """
        groups = await self._group_names()
        return any(g in groups for g in ("website_user", "website_admin", "core_admin"))

    async def _assert_route_page_visible(self, request: Request):
        """Refuse a route-backed page whose editable page has been unpublished.

        The shop, the cart and the blog index are served by their app's own route, but each
        one HAS an editable page behind it — that is what the builder opens and what the
        Published switch on it means. Only the website's catch-all consulted that flag, so
        unpublishing one of these took it out of the builder's idea of the site while the
        route carried on serving it to the public: `/blog` stayed reachable, in incognito,
        after being unpublished.

        Called from `_build_render_context`, so a route-backed page added by any module — or
        by a third party — is covered without its author having to remember this.
        """
        from fastapi import HTTPException

        if self._preview_mode or self._rendering_not_found or request is None:
            return
        # An editor browses the live site, not only the builder: they open `/blog` to look
        # at it and the admin toolbar tells them it is unpublished. Hiding it from them
        # would make that indicator unreachable and take away the ordinary way to check a
        # page before putting it back. "Unpublished" means the PUBLIC cannot see it.
        if await self._may_see_unpublished():
            return
        entry = await get_model("WebsiteTemplatePage").for_route(request.url.path)
        if entry is None:
            return
        website = await self._get_website_for_request(request)
        if website is None:
            return
        page = await get_model("WebPage").filter(
            website__id__eq=website.id, page_type__eq=entry.page_type
        ).first()
        # No page yet means nobody has taken it down — a site that has never opened the
        # builder must not have its shop 404 on it.
        if page is not None and not page.published:
            raise HTTPException(status_code=404, detail="Page not found")

    async def render_page(self, request: Request, path: str = "login"):
        """
        Override to store request, parse preview draft settings, and handle
        preview mode for unpublished/empty pages.
        """
        from fastapi import HTTPException
        from fastapi.responses import RedirectResponse

        self._current_request = request
        await self._load_preview_state(request)

        # Redirect management: an admin-defined source path takes precedence over
        # serving a page (moved/renamed URLs). Skipped in preview/builder mode.
        if not self._preview_mode:
            redirect_resp = await self._check_redirect(request, path)
            if redirect_resp is not None:
                return redirect_resp

        # In preview mode, handle empty layouts gracefully
        if self._preview_mode:
            path = path.rstrip("/")

            # Handle database selection/validation
            db_result = await self._handle_database_selection(request, path)
            if db_result is not None:
                return db_result

            # Get request context
            request_context = await self._get_request_context(request, path)

            # Fetch page (preview mode allows unpublished pages)
            page = await self._get_page(path)
            if not page:
                raise HTTPException(status_code=404, detail=f"Page '{path}' not found")

            layout_entries = await self._get_layout_entries(page)

            # In preview mode, allow empty layouts - show empty page with theme
            if not layout_entries:
                layout_entries = []

            # Build render context (theme assets, variables, etc.)
            render_context = await self._build_render_context(page, layout_entries, request_context)

            # Render blocks (may be empty in preview mode)
            rendered_blocks = await self._render_blocks(layout_entries, render_context) if layout_entries else []

            # In preview mode with no sections, add a placeholder to guide user.
            # `data-builder-placeholder` is what lets the in-place section insert remove
            # THIS and nothing else — see the `section-add` handler in web_base_template.
            if not rendered_blocks:
                placeholder_html = """
                <section data-builder-placeholder="1" style="
                    min-height: 300px;
                    display: flex;
                    flex-direction: column;
                    align-items: center;
                    justify-content: center;
                    background: linear-gradient(135deg, #f8f9fa 0%, #e9ecef 100%);
                    border: 2px dashed #dee2e6;
                    margin: 2rem;
                    border-radius: 12px;
                    text-align: center;
                    color: #6c757d;
                ">
                    <svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" style="margin-bottom: 1rem; opacity: 0.5;">
                        <rect x="3" y="3" width="18" height="18" rx="2" ry="2"></rect>
                        <line x1="12" y1="8" x2="12" y2="16"></line>
                        <line x1="8" y1="12" x2="16" y2="12"></line>
                    </svg>
                    <p style="font-size: 1.125rem; font-weight: 500; margin: 0 0 0.5rem 0;">No sections yet</p>
                    <p style="font-size: 0.875rem; margin: 0; opacity: 0.8;">Click the + button in the sidebar to add your first section</p>
                </section>
                """
                rendered_blocks = [placeholder_html]

            # Render final page (even if blocks are empty)
            html_content = await self._render_page(page, rendered_blocks, render_context)

            # Build and return response
            return await self._build_response(request, html_content, request_context)

        # Normal mode - use parent implementation
        return await super().render_page(request, path)

    async def _build_response(self, request, html_content: str, request_context: dict):
        """The page, plus the language choice the render decided to remember.

        A visitor who follows a `?lang=fr` link has made a choice as real as clicking the
        selector, and it stayed on that one URL: the parameter was read per request and
        written nowhere, so the next click reverted. This writes it, server-side, on the
        response that already carries the French page.

        Crawlers are unaffected — they ignore cookies, so each hreflang alternate still
        serves its own language at its own URL, which is what makes them alternates.
        """
        response = await super()._build_response(request, html_content, request_context)

        try:
            language_code = request.state.website_language_persist
        except AttributeError:
            language_code = None
        if language_code and request.cookies.get("website_language") != language_code:
            response.set_cookie(
                "website_language",
                language_code,
                max_age=60 * 60 * 24 * 365,
                samesite="lax",
                path="/",
            )
        return response

    async def _is_signed_in(self) -> bool:
        """Is a real person signed in on this request?

        An anonymous visitor is NOT unauthenticated: every one of them is issued a
        session for the single shared guest user, so ``env.user`` is always set on a
        public page. Membership of a real user group — staff (``core_internal``) or a
        portal customer (``core_portal``) — is what separates someone who signed in
        from the shared visitor everyone browses as. The guest carries ``core_public``
        and nothing else.
        """
        group_names = await self._group_names()
        return "core_internal" in group_names or "core_portal" in group_names

    async def _signed_in_contact(self):
        """The Contact of the person signed in on this request, or ``None`` if nobody is.

        **Never read ``env.user.contact`` directly on a public page.** The shared guest
        user has a contact of its own ("Guest User"), so that read never returns ``None``:
        it returns the SAME record to every anonymous visitor on the site. Treating it as
        "the customer" is why the storefront greeted strangers by that name, and — far
        worse — resolved every anonymous visitor's cart, wishlist and order to one shared
        contact, so one visitor could be handed another's cart and every guest order's
        address was written onto the same record.
        """
        if not await self._is_signed_in():
            return None
        env = env_ctx.get()
        user = env.user
        if not user:
            return None
        with elevate():
            await user.fetch_related("contact")
        return user.contact

    async def _apply_website_draft(self, website):
        """Overlay the builder's UNSAVED Website edits onto the record a page renders from.

        Several of the builder's panels edit fields on `Website`: the brand panel, and every
        panel an app DECLARES (`pageBuilderPanel` — the blog's display switches, and whatever
        a third party adds next). Their drafts were already being shipped to the preview and
        then read by nobody. The renderer applied a draft only where someone had hand-written
        a branch for it (`_theme`, `_brand`, `_header`, `_footer`, per-section settings), so a
        Website field previewed only if it had been anticipated in this file — which an app
        we do not ship never can be. Toggling the blog's "Comments" switch changed the panel
        and left the preview alone; every future declared setting was born broken the same way.

        Overlaying the RECORD is what makes it general instead of one more branch: every
        consumer already reads `website.<field>` — the blog route, the chrome, the SEO
        fallbacks, an app we have never seen — so a newly declared setting previews with no
        rendering code at all.

        In memory only, and only under a preview draft. A bare assignment is not a write:
        nothing marks the record dirty, so this cannot reach the database, and public traffic
        carries no draft to apply.
        """
        if not website:
            return website
        draft = self._draft_settings or {}
        # `_brand` and `_website` are the same kind of thing — a patch of Website fields —
        # and arrive under two keys only because two panels send them.
        patch = {**(draft.get("_brand") or {}), **(draft.get("_website") or {})}
        if not patch:
            return website
        fields = website.get_fields()
        for name, value in patch.items():
            # A draft key that is not a field on this model is not ours to guess at: the
            # builder's own bookkeeping travels in the same dict.
            if name in fields:
                setattr(website, name, value)
        return website

    async def _get_website_for_request(self, request: Request):
        """
        Determine which website to use based on request, with the builder's unsaved
        edits applied when one is previewing (see `_apply_website_draft`).

        Priority:
        1. ?website=identifier query param (for dev/preview)
        2. Match Host header to a Website domain — primary or alias, `www` and the bare
           domain treated as one another's counterpart
        3. Nothing claimed the host — see `_fallback_website`

        Resolving also PINS the request to that site's company (`env.enter_company`), so
        everything the request goes on to read or create belongs to the company that owns the
        site rather than to whichever companies the visitor's own account happens to allow.

        Memoised for the request: a storefront render asks for the website two or three times
        (the catalog handler, the pricing props, the render context), and each ask used to be
        its own query chain.

        Returns:
            Website object or None if no websites exist
        """
        # Every route reaches a website through here, so loading the draft here is what lets
        # a route read `website.<setting>` before it builds a render context — the blog does
        # exactly that — and still see what the builder is showing.
        await self._load_preview_draft(request)

        # Keyed on the request object, not just "have I resolved yet": a controller instance
        # serves one request today, and a memo that assumed so would be a silent
        # cross-visitor content leak on the day that stops being true.
        if self._resolved_website_request is not request:
            resolved = await self._resolve_website_for_request(request)
            # The site's company is the request's company from here on. Not `as_company()`:
            # there is no block to wrap — the decision is made partway through the request
            # and holds for the remainder of it (see Env.enter_company).
            if resolved:
                env_ctx.get().enter_company(resolved.company_id)
            self._resolved_website = resolved
            self._resolved_website_request = request

        return await self._apply_website_draft(self._resolved_website)

    async def _resolve_website_for_request(self, request: Request):
        """Which website this request belongs to, as stored. See `_get_website_for_request`.

        Runs inside `any_company()`, and it is the reason that verb exists. `Website`
        declares a `company`, so an ordinary read of it is filtered to the companies the
        READER has selected — and on a public request the reader is the guest user, whose
        allowed companies are seeded to the install company and have nothing to do with the
        host in the address bar. Filtered, a second company's site was unreachable; and
        because every fallback below was filtered identically, the visitor was not shown an
        error but the FIRST company's homepage, on the second company's domain. Nothing
        raised, and a single-company install could never see it.

        Resolve here, then get out: the caller pins the company it found and every read
        after that is scoped again.
        """
        from fullfinity.engine.models import elevate

        # elevate(): lift ACL/record rules — a visitor is not a user of this model.
        # any_company(): lift the company filter — this read is what DECIDES the company.
        with elevate(), any_company():
            Website = get_model("Website")

            # 1. Check for ?website= query param override (dev/preview)
            website_param = request.query_params.get("website")
            if website_param:
                # Try matching by code first, then by identifier
                website = await Website.filter(code__eq=website_param, active__eq=True).first()
                if not website:
                    # Fall back to identifier match
                    website = await Website.filter(identifier__eq=website_param, active__eq=True).first()
                if website:
                    return website

            # 2. Match the Host header against the site's domains (primary + aliases).
            website = await Website.for_host(request.headers.get("host", ""))
            if website:
                return website

            # 3./4. Nothing claimed this host — see `_fallback_website`.
            return await self._fallback_website(Website.normalize_host(request.headers.get("host", "")))

    async def _fallback_website(self, host: str):
        """The site to serve when the Host header matched no configured domain.

        One site is the common case and needs no thought: a fresh install ships a single
        site with a blank domain and has to serve it on localhost, on a staging URL, and on
        the customer's real domain long before anyone fills that field in.

        With several sites it is a misconfiguration — DNS points somewhere the configuration
        does not describe — and the default site is served as a last resort. That is a
        deliberate choice of a wrong answer over no answer: refusing would take a live site
        down on the day an alias is forgotten, and these are public pages rather than
        anyone's private data. What it must not do is stay quiet about it, because the
        symptom on the other end ("our new domain shows the old site") is otherwise
        indistinguishable from a DNS problem and gets debugged in the wrong place. So it is
        logged, once per host, naming the host and the fix.
        """
        Website = get_model("Website")
        sites = await Website.filter(active__eq=True).limit(2).all()
        if not sites:
            return None
        if len(sites) == 1:
            return sites[0]

        logged = self._unmatched_hosts_logged
        if logged is None:
            # Assigning through `self` shadows the class attribute with an instance one,
            # which is the whole point — see the declaration.
            logged = self._unmatched_hosts_logged = set()
        if host and host not in logged:
            logged.add(host)
            logger.warning(
                "Website routing: no site claims host %r, serving the default site instead. "
                "Add %r to that site's Domains (Website > Websites > Domains) so it stops "
                "depending on which site is the default.",
                host, host,
            )
        # Ordered, not `filter(is_default=True).first()`. The flag is settled per company
        # (Website._settle_default), so several companies each legitimately have one — and
        # an unmatched host carries no company to choose between them. Ordering makes the
        # tie-break the oldest site rather than whatever the database returned first, so the
        # same host resolves to the same site on every worker and after every restart.
        return (
            await Website.filter(active__eq=True)
            .order_by("is_default DESC", "id ASC")
            .first()
        )

    async def root(self, request: Request):
        """
        Serve the homepage based on domain routing.
        Falls back to /app redirect if no website or homepage is configured.
        """
        from fastapi.responses import RedirectResponse

        self._current_request = request
        # The homepage is a builder-edited record, so this route owns the preview flag the
        # same way `render_page` does — and controllers outlive a request, so loading it here
        # is also what keeps the previous visitor's draft out of the section check below.
        await self._load_preview_state(request)

        # Get website based on domain routing
        website = await self._get_website_for_request(request)

        if website:
            # First try the explicit homepage field
            homepage = None
            if website.homepage:
                await website.fetch_related("homepage")
                homepage = website.homepage

            # Fall back to finding the homepage (empty slug) for this website
            if not homepage:
                homepage = (
                    await get_model("WebPage")
                    .filter(website__id__eq=website.id, slug__eq="", published__eq=True)
                    .first()
                )

            # A homepage with no sections renders nothing — the module ships one WITH a
            # section (`data/default_website.yaml`), so this is a page someone emptied or
            # re-pointed. Asked through `_get_layout_entries` so the check can never disagree
            # with what the renderer would find — draft sections in preview included.
            if homepage and await self._get_layout_entries(homepage):
                return await self.render_page(request, homepage.slug or "")

            # This site exists but has nothing at `/`. Whoever typed the bare domain is a
            # VISITOR, so they get the SITE's own answer — its header, footer, type and
            # colours, and the admin toolbar if they are staff, which is the way back to the
            # builder. Sending them to /app instead would hand a shopper the staff login
            # screen as the response to typing the shop's address.
            html = await self.render_not_found(request)
            if html:
                return HTMLResponse(html, status_code=404)

        # No site at all on this install — nothing public lives here, so the root belongs to
        # the product, which is what the base controller answers too.
        return RedirectResponse(url="/app")

    async def _get_page(self, path: str):
        """
        Fetch page with multi-website routing.

        For system pages (is_system=True), returns the page without website filtering.
        For regular pages, filters by the website determined from the request.
        """
        WebPage = get_model("WebPage")

        # Who may read a page that has been taken down is ONE question, so it has one answer:
        # `_may_see_unpublished`. Asking it differently here (website_admin alone, off a raw
        # user_data read with no registry fallback) meant the same editor could open an
        # unpublished route-backed page like /blog and get a 404 on an unpublished ordinary
        # page — the same switch, two behaviours, neither of them wrong-looking on its own.
        skip_published_filter = self._preview_mode or await self._may_see_unpublished()

        # First check for system pages (login, etc.) - no website filtering
        page = await WebPage.filter(slug=path, is_system__eq=True).first()

        if page:
            # System pages don't have website/theme, return as-is
            return page

        # For non-system pages, get website from request routing
        website = None
        if self._current_request:
            website = await self._get_website_for_request(self._current_request)

        # Storefront template pages (shop/cart/product) are editable pages served by their
        # own routes, never by slug — exclude them from public catch-all resolution.
        if website:
            # Filter pages by this website
            if skip_published_filter:
                page = await WebPage.filter(slug=path, website__id__eq=website.id, page_type__eq="").first()
            else:
                page = await WebPage.filter(
                    slug=path, website__id__eq=website.id, published__eq=True, page_type__eq=""
                ).first()
        else:
            # No site resolved, so there is no site whose page this could be. Serving "any
            # page with this slug" was the old answer and it is the one thing that must not
            # happen here: on a multi-site install it hands one site's /about to a visitor of
            # another, chosen by whichever row the database returned first. `_get_website_for
            # _request` already falls back to the default site while any site exists at all
            # (see `_fallback_website`), so reaching this branch means there are no active
            # websites — and then a 404 is not merely the safe answer, it is the true one.
            page = None

        # Prefetch website and theme for rendering
        if page and page.website:
            await page.fetch_related("website")
            if page.website and page.website.theme:
                await page.website.fetch_related("theme")

        return page

    async def _get_layout_entries(self, page):
        """
        Fetch layout entries for a page.

        WebsitePageSection inherits from WebPageLayout and has its own
        template/schema/settings_data (copied from WebsiteSectionTemplate).
        No need to prefetch a section FK - data is stored directly on the record.

        In preview mode, also includes draft sections from _draft_settings["_newSections"]
        that haven't been saved yet. These are rendered alongside real sections.
        """
        # Get deleted section IDs to filter them out
        deleted_ids = set()
        if self._draft_settings and "_deletedSections" in self._draft_settings:
            deleted_ids = set(self._draft_settings["_deletedSections"])

        saved = (
            await get_model("WebPageLayout").filter(page=page).prefetch_related("block").order_by("order ASC").all()
        )

        # A plain LIST, always: unsaved draft sections are appended to it below. `.all()`
        # is a recordset, which has no `append` — the attribute read went to its per-record
        # delegation and the preview died with a SingletonError, unless a pending deletion
        # had happened to turn it into a list first. Sections marked for deletion but not
        # yet saved are left out.
        entries = [e for e in saved if e.id not in deleted_ids]

        # Add draft sections from _newSections (unsaved new sections)
        if self._draft_settings and "_newSections" in self._draft_settings:
            new_sections = self._draft_settings["_newSections"]
            for section_data in new_sections:
                # Skip sections that target a different page
                section_page_id = section_data.get("page")
                if section_page_id and section_page_id != page.id:
                    continue

                # Create a lightweight object that mimics a layout entry
                draft_entry = _DraftLayoutEntry(
                    id=section_data.get("id"),  # Temporary negative ID
                    name=section_data.get("name", "New Section"),
                    template_identifier=section_data.get("template_identifier"),
                    settings_data=section_data.get("settings_data", {}),
                    order=section_data.get("order", 999),
                )
                entries.append(draft_entry)

            # Re-sort by order to interleave draft sections correctly
            entries = sorted(entries, key=lambda e: e.order or 0)

        return entries

    async def portal_frame(self, render_context: dict) -> str:
        """The customer portal's frame is this site's own choice (`Website.portal_frame`)."""
        website_id = render_context.get("_website_id")
        if not website_id:
            return await super().portal_frame(render_context)
        with elevate():
            website = await get_model("Website").filter(id=website_id).first()
        return website.portal_frame if website and website.portal_frame else "Website"

    async def portal_header_chrome(self, render_context: dict) -> dict:
        """The portal's app header takes the site header's own brand and controls — `chrome_brand`
        and `chrome_compact_controls` from the shared chrome macros, rendered with the context the
        site header is rendered with."""
        signed_in = bool(render_context.get("portal_signed_in"))
        values = {
            # A visitor who came by a link has no account here: they get "Sign in", as on the site.
            "is_authenticated": signed_in,
            "t": render_context.get("t") or (lambda s, **k: s.format(**k) if k else s),
        }

        def render(source):
            return Markup(compile_template(source).render(render_context, **values))

        return {
            # Leading to the website's home, as in the site header: the way back to the site.
            "brand": render("{{ chrome_brand() }}"),
            "controls": render("{{ chrome_compact_controls() }}"),
        }

    async def _build_render_context(self, page, layout_entries, request_context):
        """Add theme assets, SEO meta, and variables to render context."""
        # The theme, brand and chrome resolved below all read the builder's draft, so it
        # is loaded HERE rather than left to each route to remember — that way every page
        # rendered on this chrome previews correctly, including ones from modules that
        # know nothing about the builder. No-op outside preview, and for a route that
        # already loaded it.
        await self._load_preview_draft(self._current_request)
        # Same argument: a route-backed page's Published switch has to be honoured by the
        # app route that serves it, and an author of one of those routes should not have to
        # know that. See `_assert_route_page_visible`.
        # A redirect is asked FIRST, and deliberately: "send this address somewhere else" is
        # an instruction about the address, and it outranks whatever is or is not at the far
        # end of it. Taking a page down and pointing its URL at a replacement is the ordinary
        # way to retire a section of a site, and answering that with a 404 would make the two
        # settings cancel each other out. It is also why the catch-all checks redirects before
        # it looks for a page at all.
        await self._assert_not_redirected(self._current_request)
        await self._assert_route_page_visible(self._current_request)

        context = await super()._build_render_context(page, layout_entries, request_context)

        # Get language settings with multiple sources
        env = env_ctx.get()
        date_format = "MM/DD/YYYY"
        language_id = None
        current_language_code = "en"
        current_language_direction = "ltr"

        # The languages THIS SITE offers. Per site, not per install: two sites on one
        # database routinely sell into different markets, and offering a visitor a language
        # nobody wrote content for on that site is worse than not offering it. A site that
        # names none offers every active language, which is how every site behaved before
        # the field existed.
        Language = get_model("Language")
        site = None
        if self._current_request:
            site = await self._get_website_for_request(self._current_request)
        with elevate():
            active_languages = await Language.filter(active=True).order_by("name ASC").all()
            site_default_language = None
            if site is not None:
                await site.fetch_related("languages", "default_language")
                offered = [lang for lang in (site.languages or []) if lang.active]
                if offered:
                    offered_ids = {lang.id for lang in offered}
                    active_languages = [
                        lang for lang in active_languages if lang.id in offered_ids
                    ]
                site_default_language = site.default_language

        # Build languages list for template
        # `name` is the endonym where there is one: a visitor switching TO a language cannot
        # read the one the site is currently in, so an English list is unusable to exactly
        # the person who needs it. The English name rides along for the language they can read.
        languages_list = [
            {
                "code": lang.code,
                "name": (lang.native_name or "").strip() or lang.name,
                "english_name": lang.name,
                "direction": lang.direction or "ltr",
            }
            for lang in active_languages
        ]
        context["_languages"] = languages_list if len(languages_list) > 1 else []
        offered_codes = {lang.code for lang in active_languages}

        # Determine language: 1) ?lang=, 2) a signed-in person's profile language, 3) the
        # switcher cookie, 4) Accept-Language, 5) the site's own default, 6) English.
        #
        # The profile beats the cookie for someone signed in: the cookie belongs to the
        # BROWSER and may predate their signing in (a language picked as a guest, or by
        # whoever used the machine before), while the profile is the choice they made for
        # themselves — and the switcher writes it (`set_website_language`), so the two
        # agree for anyone who changes language while signed in.
        selected_language = None
        language_from_param = False
        request = self._current_request
        accept_header = request.headers.get("accept-language") if request else None

        # The signed-in person's own record. Never the shared guest user: every anonymous
        # visitor resolves to it, so its `language`/`timezone` would bleed between strangers.
        profile_user = None
        if env.user and await self._is_signed_in():
            try:
                with elevate():
                    profile_user = await (
                        get_model("User").filter(id=env.user.id).prefetch_related("language").first()
                    )
                if profile_user and profile_user.identifier == "core_guest_user":
                    profile_user = None
            except Exception:
                profile_user = None

        async def _offered(code):
            # Only a language this site offers. Every source here is visitor-supplied or
            # visitor-chosen, and a site that has withdrawn a language should not still be
            # reachable in it by an old cookie, link or profile.
            if not code or code not in offered_codes:
                return None
            with elevate():
                return await Language.filter(code=code, active=True).first()

        if request:
            # An explicit ?lang= query param wins (this is the crawlable per-language URL the
            # hreflang alternates point at).
            lang_param = request.query_params.get("lang")
            selected_language = await _offered(lang_param)
            language_from_param = selected_language is not None

        if not selected_language and profile_user and profile_user.language:
            selected_language = await _offered(profile_user.language.code)

        if not selected_language and request:
            selected_language = await _offered(request.cookies.get("website_language"))

        if not selected_language and request:
            # Choose the best language this site offers from the browser's Accept-Language
            # header (strictly per-request, no shared state). A browser asking for a language
            # the site does not publish falls through rather than landing on an empty
            # translation.
            selected_language = match_accept_language(accept_header, active_languages)

        if not selected_language and site_default_language is not None:
            # The site's own answer for "a visitor we could not place". Without it every
            # such visitor gets English, including on a site that publishes none.
            selected_language = site_default_language

        if selected_language:
            date_format = selected_language.date_format or "MM/DD/YYYY"
            language_id = selected_language.id
            current_language_code = selected_language.code
            current_language_direction = selected_language.direction or "ltr"

        context["date_format"] = date_format
        context["_language"] = current_language_code
        context["_language_direction"] = current_language_direction

        # How dates and numbers are WRITTEN — a separate question from which translation is
        # read. The reader's own regional form of the page language (an Australian on the
        # English site writes "10 Nov 2026", an Indian groups 1,23,45,678), from CLDR, so it
        # holds for every region whether or not the site has a Language record for it. See
        # engine/locale_format.py.
        format_candidates = []
        if profile_user and profile_user.language:
            format_candidates.append(profile_user.language.code)
        format_candidates.extend(accept_language_tags(accept_header))
        format_locale = formatting_locale(current_language_code, format_candidates)
        context["_format_locale"] = format_locale
        context["_locale"] = number_locale_for(format_locale)

        # The reader's time zone. The browser reports its own in the `ff_tz` cookie (the
        # islands framework writes it on every public page). A signed-in person reads their
        # STORED zone, which follows that device while "Set Time Zone Automatically" is on and
        # stays put once they have chosen one (`User.reader_timezone`) — so the page, the app
        # and the emails we send them agree. An anonymous visitor has only the cookie.
        # None means UTC.
        device_zone = request.cookies.get(TZ_COOKIE) if request else None
        if profile_user:
            with elevate():
                tz = await profile_user.reader_timezone(device_zone)
        else:
            tz = resolve_timezone(device_zone)
        context["_timezone"] = tz
        # Following a `?lang=` link used to change the page and nothing else: the parameter
        # was read per request and never written anywhere, so the next click reverted to the
        # cookie or the browser's header. Flagged on the request here and turned into a
        # Set-Cookie by `_build_response`, so the choice a visitor made by following an
        # hreflang alternate actually holds. Written only for an EXPLICIT parameter — never
        # for an Accept-Language guess, which would freeze a passing inference into a
        # decision the visitor never made.
        if language_from_param and self._current_request is not None:
            try:
                self._current_request.state.website_language_persist = current_language_code
            except AttributeError:
                pass
        # Ambient language for backend date formatting during this render (the |date filter
        # reads it from context; direct strftime in render helpers reads the contextvar).
        language_ctx.set(current_language_code)
        # The same reader, for Python that formats outside a template during this request
        # (a route's price label, a model's slot list): see engine/locale_format.py.
        format_locale_ctx.set(format_locale)
        reader_timezone_ctx.set(tz)

        # Load translations and add t() function
        translations = await load_translations_for_language(env, language_id)
        context["t"] = create_translate_function(translations)
        context["_translations"] = translations  # exposed to islands via window.__ffTranslations

        # Add SEO fields if present on page. The prose ones are translated per record, and
        # plain attribute access deliberately returns the SOURCE — so the reader's language
        # is applied with `translated()`, exactly as a section's copy is.
        if page and page.meta_description:
            context["meta_description"] = page.translated("meta_description")
        if page and page.og_image:
            context["og_image"] = page.og_image
        if page and page.meta_keywords:
            context["meta_keywords"] = page.translated("meta_keywords")
        if page and page.canonical_url:
            context["canonical_url"] = page.canonical_url
        # System pages (login, signup, password reset, …) and any page whose editor
        # ticked "no index" are kept out of search results. is_system defaults every
        # non-content system page to noindex without a per-seed flag, so a new auth
        # page can never leak into the index just because someone forgot to set it.
        if page and (page.seo_noindex or page.is_system):
            context["seo_noindex"] = True

        # Add current datetime for templates (e.g., copyright year)
        context["now"] = utc_now()

        # Helper to convert attachment ID to filestore URL
        def get_attachment_url(attachment_id):
            if attachment_id and isinstance(attachment_id, int):
                return f"/filestore/view/{attachment_id}"
            return None

        # Fetch navigation menu for the website
        # For system pages (login, etc.) that don't have a website field,
        # resolve the website from the current request to show correct branding
        website_id = None
        website_name = None
        website_logo = None
        website_logo_dark = None
        website_obj = None
        # The website whose chrome (header/footer) will be rendered further down, once the
        # auth context those templates read has been built.
        chrome_website = None

        if page and page.website:
            # Page has explicit website - use it
            if isinstance(page.website, int):
                website_id = page.website
                website_obj = await get_model("Website").filter(id__eq=website_id).first()
            else:
                website_obj = page.website
                website_id = page.website.id
        elif self._current_request:
            # No website on page (system pages) - resolve from request
            website_obj = await self._get_website_for_request(self._current_request)

        # A page carrying its own website arrives here without passing the resolver, so the
        # builder's unsaved edits are applied on this path too — otherwise the brand and the
        # app settings above a previewed page would be the saved ones while the panel beside
        # it shows something else.
        website_obj = await self._apply_website_draft(website_obj)
        if website_obj:
            website_id = website_obj.id
            website_name = website_obj.name
            website_logo = get_attachment_url(website_obj.logo)
            website_logo_dark = get_attachment_url(website_obj.logo_dark)

        # Analytics: inject the site's Google Analytics (GA4) id when configured.
        context["google_analytics_id"] = website_obj.google_analytics_id if website_obj else None

        # Site-wide SEO fallbacks: a page that sets no meta of its own inherits the
        # website's configured defaults, so every page ships a sensible title /
        # description / social image instead of a bare page name and no card.
        # The title itself is composed by `_page_title`, from these two and the page.
        context["_site_default_title"] = (
            website_obj.translated("default_meta_title")
            if website_obj and website_obj.default_meta_title else None
        )
        if website_obj:
            if not context.get("meta_description") and website_obj.default_meta_description:
                context["meta_description"] = website_obj.translated("default_meta_description")
            if not context.get("og_image") and website_obj.default_og_image:
                context["og_image"] = get_attachment_url(website_obj.default_og_image)

        # Absolute-URL SEO context for social cards + structured data. og:image/og:url
        # must be absolute for most crawlers, and Organization/WebSite JSON-LD needs the
        # site name + logo. Computed once here and consumed by the base template.
        seo_base = ""
        if self._current_request:
            seo_base = self._site_base_url(self._current_request, website_obj)
        context["seo_base_url"] = seo_base
        context["seo_site_name"] = website_name or ""
        # What the builder's SEO panel shows; the render composes the same answer again at
        # render time, after the route has had its last word on the page's name.
        context["meta_title"] = self._page_title(page, context)
        cur_path = self._current_request.url.path if self._current_request else "/"
        context["canonical_url"] = canonical_url_for(
            context.get("canonical_url"),
            seo_base,
            cur_path,
            page_param=self._current_request.query_params.get("page") if self._current_request else None,
            language=current_language_code if language_from_param else None,
            noindex=bool(context.get("seo_noindex")),
        )
        context["seo_url"] = context.get("canonical_url") or (f"{seo_base}{cur_path}" if seo_base else None)
        if website_logo:
            context["seo_logo_url"] = (
                website_logo if website_logo.startswith("http") else f"{seo_base}{website_logo}"
            )
        # og:type is "website" unless a route sets it (e.g. product pages → "product").
        context.setdefault("og_type", "website")

        # hreflang alternates: the same path with an explicit ?lang= per active
        # language, so search engines have a crawlable URL for each language
        # (the on-site selector still uses a cookie).
        hreflang_links = []
        if languages_list and len(languages_list) > 1 and self._current_request:
            base = self._site_base_url(self._current_request, website_obj)
            cur_path = self._current_request.url.path or "/"
            for lang in languages_list:
                hreflang_links.append(
                    {
                        "code": lang["code"],
                        "url": f"{base}{cur_path}?lang={lang['code']}",
                    }
                )
        context["hreflang_links"] = hreflang_links

        # Load theme from website (works for both regular pages and system pages)
        # Check if we're in preview theme mode (load from filesystem)
        if self._preview_theme_module_id:
            # A preview must override page templates too, or the preview shows the new theme's
            # sections inside the old theme's post/course/product pages.
            active_theme_module.set(self._preview_theme_module_id)
            await self._apply_preview_theme(context, self._preview_theme_module_id)
        elif website_obj:
            # Normal mode - get theme from resolved website
            theme = None
            theme_module_id = None
            theme_module_identifier = None
            theme_base = None

            # Fetch theme and theme_module from website
            with elevate():
                await website_obj.fetch_related("theme")
                if website_obj.theme:
                    theme = website_obj.theme
                    await theme.fetch_related("theme_module")
                    if theme.theme_module:
                        theme_module_id = theme.theme_module.id
                        theme_module_identifier = theme.theme_module.identifier
                        theme_base = f"/{theme.theme_module.identifier}/static"

            # Store theme_module_id for _render_block to use for template lookups
            context["_theme_module_id"] = theme_module_id

            # And publish the theme's IDENTIFIER for the request, so a module rendering a page
            # template of its own (a blog post, a course, a product) can let the theme override
            # it — the same override a section already gets by identifier. Set on every path,
            # including to None: this is a per-request contextvar and a stale value from an
            # earlier request would style one site's page with another site's markup.
            active_theme_module.set(theme_module_identifier)

            # No fallback base: a theme's assets live in its own theme MODULE, and every Theme
            # record is created by the module scan with `theme_module` set. There used to be a
            # `/website/static/themes/<identifier>` fallback here for a theme without one — a
            # directory that has never existed and that `website`'s manifest never mounted, so
            # every URL it produced 404'd in silence. A theme we genuinely cannot resolve a base
            # for contributes no assets at all, rather than a stylesheet link that cannot load.

            # Load theme assets if we have a theme
            if theme:
                # Handle both full URLs (CDN) and relative paths. A theme-relative path is
                # stamped like any other module asset — it is the file a designer edits most,
                # and leaving it unstamped is what kept serving the previous stylesheet after
                # a theme change (see stamped_asset_url).
                def resolve_asset_path(path):
                    if path.startswith("http://") or path.startswith("https://") or path.startswith("//"):
                        return path
                    if not path.startswith("/") and not theme_base:
                        return None  # relative to a base we do not have — see above
                    url = path if path.startswith("/") else f"{theme_base}/{path}"
                    return stamped_asset_url(url)

                context["theme_css"] = [u for u in (resolve_asset_path(f) for f in (theme.css_files or [])) if u]
                context["theme_js"] = [u for u in (resolve_asset_path(f) for f in (theme.js_files or [])) if u]

                # Draft settings ("_theme" in draft_settings) are the live-preview overlay.
                draft = (self._draft_settings or {}).get("_theme")
                context["theme_variables"] = theme.resolve_variables(draft=draft)
                context["theme_identifier"] = theme.identifier

                # Check if theme supports dark mode toggle
                context["supports_dark_mode"] = theme.supports_dark_mode or False

        # Get company logo from website's company (for login page, etc.)
        # Use elevate() to bypass permission checks for unauthenticated users
        company_logo = None
        if website_obj:
            with elevate():
                await website_obj.fetch_related("company")
            if website_obj.company and website_obj.company.image:
                company_logo = get_attachment_url(website_obj.company.image)
        context["company_logo"] = company_logo

        # ONE resolved brand name, so no chrome has to decide. The site's own name first — that is
        # what a site is called — then the company's, then a neutral word. The company fallback
        # matters for a site whose record was never named: "Home" in the header of a real business
        # reads as an unfinished install, and the company name is right there.
        #
        # It does NOT rescue a site whose record is named for the ADMIN who created it. "Main
        # Website" is the module's default label, and printing it as the brand is what this site
        # did on every page — including `og:site_name`, so link previews said it too. The fix for
        # that is naming the record; this only makes sure the fallback chain is sensible.
        company_name = None
        if website_obj:
            with elevate():
                await website_obj.fetch_related("company")
                if website_obj.company:
                    company_name = website_obj.company.name
        context["company_name"] = company_name
        context["brand_name"] = website_name or company_name or "Home"

        if website_obj:
            # Get the main navigation menu from website.default_menu
            await website_obj.fetch_related("default_menu")
            menu = website_obj.default_menu
            if menu:
                # Fetch all menu items with their linked pages and mega menu sections
                menu_items = (
                    await get_model("WebsiteMenuItem")
                    .filter(menu__id__eq=menu.id, active__eq=True)
                    .prefetch_related("page", "mega_menu_section")
                    .order_by("sequence ASC")
                    .all()
                )

                # Build nested navigation structure
                # First, create a dict of all items by ID
                items_by_id = {}
                for item in menu_items:
                    url = item.url
                    if not url and item.page:
                        url = f"/{item.page.slug}"

                    # Render mega menu section if present
                    mega_menu_html = None
                    if item.mega_menu_section:
                        mega_menu_html = await self._render_mega_menu_section(
                            item.mega_menu_section, item.mega_menu_settings or {}, context
                        )

                    items_by_id[item.id] = {
                        "id": item.id,
                        "label": item.label,
                        "url": url or "#",
                        "open_in_new_tab": item.open_in_new_tab,
                        "icon": item.icon,
                        "mega_menu_html": mega_menu_html,
                        # `parent_id`, not `parent`. The query above prefetches `page` and
                        # `mega_menu_section` but never `parent`, so `item.parent` is not the id
                        # this dict is keyed by — and the nesting below then finds no parent for
                        # anything and files every item as top-level. A nested menu therefore
                        # rendered FLAT: a "Resources" group and its five entries came out as six
                        # sibling links in the bar, and no dropdown or mega panel ever opened,
                        # because the header only draws one for an item that has children.
                        "parent_id": item.parent_id,
                        "children": [],
                    }

                # Build hierarchy - attach children to parents
                nav_items = []
                for item_id, item_data in items_by_id.items():
                    parent_id = item_data.pop("parent_id")
                    if parent_id and parent_id in items_by_id:
                        items_by_id[parent_id]["children"].append(item_data)
                    else:
                        # Top-level item
                        nav_items.append(item_data)

                # Sort children by sequence (items are already sorted, but children need reordering)
                def sort_children(items):
                    for item in items:
                        if item["children"]:
                            sort_children(item["children"])

                sort_children(nav_items)
                context["nav_items"] = nav_items
            # Brand needs no draft handling of its own: `name` and `logo` are Website fields,
            # so `_apply_website_draft` has already put the unsaved values on the record these
            # were read from — including the logo, which the brand panel sends as the
            # attachment id the column itself stores, resolved by the same call as a saved one.
            context["website_name"] = website_name
            context["website_logo"] = website_logo
            context["website_logo_dark"] = website_logo_dark
            context["_website_id"] = website_id  # For blog/section scoping
            chrome_website = website_obj

        # Add user authentication info for navbar. Resolved ONCE here because the admin
        # toolbar further down keys on the same list — reading groups twice invites the
        # two answers to drift.
        user_data = env.user_data
        group_names = await self._group_names()
        is_authenticated = "core_internal" in group_names or "core_portal" in group_names

        context["is_authenticated"] = is_authenticated
        if is_authenticated:
            context["user_display_name"] = user_data.get("name", "") or (env.user.name if env.user else "")

        # Global header/footer are rendered HERE, after the auth context exists — they read
        # `is_authenticated` and `user_display_name` to draw the account menu. Rendering them
        # earlier (where the website object is first resolved) meant those names were still
        # undefined, so a header showed "Sign in" to a signed-in user: an undefined name is
        # falsy in Jinja, and the account branch simply never ran. The built-in navbar never
        # hit this because it lives in the base template, rendered last with a full context.
        #
        # An unset header leaves header_html empty and the base template falls back to the
        # built-in navigation bar, so a site is unchanged until it picks one.
        # Anything a header draws that a MODULE supplies is resolved here, ahead of the
        # render below — an extension cannot do it in its own `_build_render_context`,
        # because that code runs after this whole method returns. Unconditional: the
        # fallback bar draws the same contributions, so it needs the same variables.
        await self._chrome_context(context, request_context)

        if chrome_website:
            await chrome_website.fetch_related("header_template", "footer_template")
            context["header_html"] = await self._render_header_template(
                chrome_website.header_template, context, website=chrome_website
            )
            context["footer_html"] = await self._render_footer_template(
                chrome_website.footer_template, context, website=chrome_website
            )

        # Check if user is an internal user (for admin toolbar)
        is_internal_user = "core_internal" in group_names
        context["is_internal_user"] = is_internal_user

        # Build toolbar data for internal users (admin toolbar on public website)
        if is_internal_user:
            # WHICH record is on screen is a question the builder contract already answers,
            # so the toolbar asks it rather than assuming a WebPage. It used to report
            # `page.published` and a page-builder link built from the page's id — on a blog
            # post or a product, that is a different record's publish state and a link to
            # somebody else's page. Every installed type answers for its own paths, so a
            # type we do not ship gets a correct toolbar with no code here.
            record_ref = None
            if context.get("_website_id") and self._current_request:
                record_ref = await get_model("WebsiteBuilderContentType").resolve_path(
                    context["_website_id"], self._current_request.url.path
                )
            published = bool(page.published) if page else False
            if record_ref:
                owner = await get_model(record_ref["model"]).filter(id__eq=record_ref["id"]).first()
                if owner:
                    publish = (await owner.builder_payload()).get("publish") or {}
                    # A type with nothing to publish (a lesson) says so, and the toolbar
                    # keeps quiet instead of inventing a state for it.
                    published = bool(publish.get("value")) if publish.get("kind") != "none" else None
            toolbar_data = {
                "websiteId": context.get("_website_id"),
                "userGroups": group_names,
                "pageType": record_ref["identifier"] if record_ref else "page",
                "pageId": record_ref["id"] if record_ref else (page.id if page else None),
                "published": published,
                # A route with no record behind it (cart, checkout) has nothing to open in
                # the builder, so the link is absent rather than pointing at "None".
                "editUrl": (
                    f"/app/website/page-builder/{record_ref['identifier']}/{record_ref['id']}"
                    if record_ref
                    else None
                ),
                "metaTitle": context.get("meta_title") or "",
                "metaDescription": context.get("meta_description") or "",
                "hasMultipleLanguages": len(context.get("_languages", [])) > 0,
                # What "New …" creates here — a post under /blog, a page beside a page,
                # and nothing at all where no website content is on screen (the portal).
                "createType": (
                    await get_model("WebsiteBuilderContentType").creatable_at(
                        self._current_request.url.path,
                        record_ref["identifier"] if record_ref else None,
                    )
                    if self._current_request
                    else None
                ),
            }
            context["toolbar_data"] = toolbar_data

        # Always filter out "Sign in" (/app) nav item - the template handles auth display separately
        if context.get("nav_items"):
            context["nav_items"] = [item for item in context["nav_items"] if item.get("url") != "/app"]

        return context

    async def _apply_preview_theme(self, context: dict, theme_module_id: str):
        """
        Apply preview theme from filesystem to render context.

        Loads theme data directly from the module's views/theme.json file,
        allowing preview even if theme is not installed in the database.

        Usage: Add ?preview_theme=website_obsidian_theme to any page URL
        """
        module_path = Path(f"fullfinity/modules/{theme_module_id}")
        if not module_path.exists():
            return  # Theme not found, don't override

        theme_json_path = module_path / "views" / "theme.json"
        if not theme_json_path.exists():
            return  # No theme.json, don't override

        with open(theme_json_path) as f:
            data = json.load(f)
            theme_data = data[0] if isinstance(data, list) else data

        # Build theme base path
        theme_base = f"/{theme_module_id}/static"
        css_files = theme_data.get("css_files", ["css/main.css"])
        js_files = theme_data.get("js_files", [])

        def resolve_asset_path(path):
            if path.startswith("http://") or path.startswith("https://") or path.startswith("//"):
                return path
            return stamped_asset_url(f"{theme_base}/{path}")

        context["theme_css"] = [resolve_asset_path(f) for f in css_files]
        context["theme_js"] = [resolve_asset_path(f) for f in js_files]

        # For preview, DON'T apply css_variables or color settings from theme.json.
        # Let the CSS file's :root defaults take over (which is light mode).
        # Only pass non-color template variables needed for Jinja rendering.
        # Color types would override CSS defaults with dark mode values.
        template_variables = {}
        color_types = {"color"}  # Setting types that become CSS variables
        for group in theme_data.get("settings_schema", []):
            for setting in group.get("settings", []):
                setting_type = setting.get("type", "")
                if setting_type != "header" and setting_type not in color_types and "id" in setting:
                    template_variables[setting["id"]] = setting.get("default", "")

        context["theme_variables"] = template_variables  # No css_variables or colors
        context["supports_dark_mode"] = theme_data.get("supports_dark_mode", False)

        # Don't override section templates - use the page's existing sections
        # Just apply the theme's CSS/JS styling
        context["_theme_module_id"] = None

    async def _resolve_section_template(self, identifier: str, theme_module_id):
        """The record that should RENDER an identifier: the active theme's, else the base's.

        Every surface that renders a section by identifier — page sections, the header and
        footer, a menu item's mega menu — needs the same two-step answer, so it lives once.

        The fallback names the BASE module rather than taking whatever row comes back first.
        Each theme ships its own copy of an identifier, and with no theme in force "first"
        is a database ordering, not a decision: an unthemed site would render whichever
        installed theme's markup happened to sort first, and switching that answer is as
        invisible as installing an unrelated theme.
        """
        WebsiteSectionTemplate = get_model("WebsiteSectionTemplate")
        with elevate():
            if theme_module_id:
                themed = await WebsiteSectionTemplate.filter(
                    identifier__eq=identifier,
                    source_module__id__eq=theme_module_id,
                ).first()
                if themed:
                    return themed
            base_module = await get_model("Module").filter(identifier="website").first()
            if base_module:
                base = await WebsiteSectionTemplate.filter(
                    identifier__eq=identifier,
                    source_module__id__eq=base_module.id,
                ).first()
                if base:
                    return base
            # A third-party identifier the base never shipped still has to render.
            return await WebsiteSectionTemplate.filter(identifier__eq=identifier).first()

    async def _render_mega_menu_section(self, section_template, user_settings: dict, render_context: dict) -> str:
        """Render a section template as a menu item's dropdown content.

        A mega menu is an ordinary section, so it gets the section system's full vocabulary
        for free — any layout, edited by the same schema-driven controls as a page section.

        Resolved from the IDENTIFIER, exactly as page sections and chrome are, never from the
        stored record. Every theme ships its own copy of an identifier, so the saved FK points
        at whichever copy happened to be offered when the menu item was configured — and that
        copy is the wrong markup, or gone entirely, the moment the site switches theme. Menu
        items were the last place still rendering the record it was handed.
        """
        template_record = await self._resolve_section_template(
            section_template.identifier, render_context.get("_theme_module_id")
        )
        if not template_record:
            return ""

        # Schema defaults, then shipped content, then what the menu item saved — the same
        # resolution chrome and page sections use. This merged only the last two: a mega-menu
        # section whose setting declared its default in its schema entry read as absent, which is
        # how a switch shown as ticked on the settings form did nothing at render.
        settings = resolve_chrome_settings(template_record, user_settings)

        # A mega menu may need data nobody types in: the app catalogue behind an "Apps" panel is
        # the same records the catalogue page draws, and duplicating fifty names, icons and links
        # into a menu item's settings is how a menu comes to disagree with the page it links to.
        #
        # `context_provider` is the declaration a dynamic section already carries, so it answers
        # here too. Until now it was honoured ONLY by the builder's preview, and the live page
        # relied on a controller hooking `_render_block` — a mechanism the mega path does not go
        # through. So a dynamic mega menu had no way to get its data at all, in either direction.
        mega_context = dict(render_context)
        website = render_context.get("website") or render_context.get("_website")
        if website is None:
            website = await self._section_website(render_context)
        try:
            # No page: a mega menu belongs to the header, not to the page under it.
            mega_context.update(await template_record.section_data(website, settings, None))
        except Exception as error:
            # A provider failure costs the panel its data, never the page its header.
            logger.warning("Mega menu section data for %s failed: %s", template_record.identifier, error)
        if template_record.context_provider:
            try:
                provider = _resolve_dotted_callable(template_record.context_provider)
                if provider is not None:
                    mega_context.update(await provider(website) or {})
            except Exception as error:
                # A provider failure costs the panel its data, never the page its header.
                logger.warning(
                    "Mega menu context provider %s failed: %s",
                    template_record.context_provider,
                    error,
                )

        try:
            template = compile_template(template_record.template)
            return template.render(
                settings=settings,
                section_id=f"mega-menu-{template_record.id}",
                **mega_context,
            )
        except Exception as e:
            # A broken dropdown must not take the whole page down with it.
            return Markup('<div class="text-danger p-3">Error rendering mega menu: {}</div>').format(e)

    async def _render_global_chrome(
        self, template, render_context: dict, *, slot: str, saved_settings=None
    ) -> str:
        """Render a global chrome section — the page header or footer.

        The two differ only in which template and settings they carry. Resolution (the
        active THEME's version of the identifier first, then the base one), settings
        precedence (template defaults, then what the site saved, then the live-preview
        draft) and the render itself are identical, so they share this rather than being
        two near-identical methods that drift.

        Theme-override-then-base is what lets the shared header/footer variants live once
        in this module while any theme may still ship its own markup for an identifier it
        wants to restyle.
        """
        # Resolve from the IDENTIFIER the site chose, never the record. The stored FK can
        # point at a theme's private copy, and that copy is the wrong markup — or gone — the
        # moment the site switches theme. Page sections already store an identifier for
        # exactly this reason; chrome was the odd one out.
        # A live-preview draft may also swap WHICH chrome renders, not just its settings — the
        # builder's style picker is a draft edit like everything else, so it must show in the
        # preview before it is saved. Carried as an IDENTIFIER for the same reason the stored
        # value is one: a theme's private copy is the wrong record the moment the theme changes.
        draft_identifier = (self._draft_settings or {}).get(f"_{slot}_template")
        identifier = draft_identifier or (template.identifier if template else None)
        if not identifier:
            return ""

        template_record = await self._resolve_section_template(
            identifier, render_context.get("_theme_module_id")
        )
        if not template_record:
            return ""

        settings = resolve_chrome_settings(
            template_record,
            saved_settings,
            # Live preview overlays everything, keyed per slot ("_header" / "_footer").
            (self._draft_settings or {}).get(f"_{slot}"),
        )

        # Whether the header asked to stick, for the shell to act on. A chrome variant cannot pin
        # ITSELF: `position: sticky` pins an element within its containing block, and the header
        # sits inside a <header> wrapper exactly as tall as it — so there is no room to move in and
        # it scrolls away with the page. The shell owns the wrapper and therefore owns the pinning.
        #
        # Passed as the resolved SETTING rather than sniffed from a class name. The shell used to
        # key on Bootstrap's `.sticky-top`, which meant a header not built on Bootstrap had no way
        # to ask: this pack's header declares `sticky: true`, rendered `position: sticky` on itself,
        # and scrolled away anyway — a tick box that did nothing, with nothing to see in the markup.
        if slot == "header":
            render_context["header_sticky"] = bool(settings.get("sticky"))

        # A header draws the module-contributed action buttons (the shop's cart) through
        # `chrome_action_anchor()`, which reads them off the context — so they have to be
        # resolved BEFORE this render, not with the page. Resolved here rather than at each
        # of the three call sites that render chrome; memoised on the context, so the page
        # render below reuses the same string.
        await self.resolve_navbar_actions(render_context)

        try:
            # Behaviour macros are prepended to the source so a variant can CALL the auth
            # menu, language selector and nav rather than owning a copy of each. An
            # {% include %} is not available here: chrome is compiled from a string by an
            # environment with no loader.
            compiled = compile_template(template_record.template)
            # `chrome_identifier` is the header/footer STYLE the site chose. A theme may draw
            # several styles from one markup (one header, four layouts) and needs to know which
            # one is wanted; a stored setting cannot say, because one settings dict serves
            # whichever style is picked and would carry a layout across to the next.
            return compiled.render(
                settings=settings, section_id=f"global-{slot}",
                chrome_identifier=identifier, **render_context
            )
        except Exception as e:
            return Markup('<div class="text-danger p-3">Error rendering {}: {}</div>').format(slot, e)

    def _social_settings(self, website) -> dict:
        """Website-level social links, in the flat `social_<network>` shape the chrome
        templates read. Site values win over a template's defaults."""
        settings = {}
        links = (website.social_links if website else None) or {}
        for network in ("facebook", "twitter", "linkedin", "instagram", "youtube", "tiktok", "github"):
            if links.get(network):
                settings[f"social_{network}"] = links[network]
        if any(links.values()):
            settings["show_social"] = True
        return settings

    async def _render_header_template(self, header_template, render_context: dict, website=None) -> str:
        """Render the site-wide header. Empty string when no template is chosen, which is
        what makes the base template fall back to the built-in navigation bar."""
        # A drafted style must preview even when NOTHING is saved for the slot — which is the
        # normal case for a site that has never chosen one ("None" in the picker). Bailing on
        # the saved value alone made the draft unreachable for exactly those sites.
        if not header_template and not (self._draft_settings or {}).get("_header_template"):
            return ""
        saved = dict((website.header_settings if website else None) or {})
        saved.update(self._social_settings(website))
        return await self._render_global_chrome(
            header_template, render_context, slot="header", saved_settings=saved
        )

    async def _render_footer_template(self, footer_template, render_context: dict, website=None) -> str:
        """Render the site-wide footer, shown on every page including system pages
        (login, signup) — which is why it is resolved here and not per page."""
        # Same as the header: a drafted style has to preview with nothing saved for the slot.
        if not footer_template and not (self._draft_settings or {}).get("_footer_template"):
            return ""
        saved = dict((website.footer_settings if website else None) or {})
        saved.update(self._social_settings(website))
        return await self._render_global_chrome(
            footer_template, render_context, slot="footer", saved_settings=saved
        )


    async def _section_settings(self, layout_entry, render_context: dict) -> dict:
        """The settings a section renders with for THIS request: its saved settings, unless a
        module overrides this to show a visitor something else (a page experiment's variant).
        Extend with `__inherit__ = "web"` and call super(); return a new dict, never mutate the
        record's own `settings_data` (it is persisted content)."""
        return layout_entry.settings_data if layout_entry and layout_entry.settings_data else {}

    async def _section_website(self, render_context: dict):
        """The Website a section's data is read for — fetched once per page render and kept on
        the render context, since every section of the page asks for the same one. Elevated: a
        visitor has no read access to Website records."""
        if "_section_website" not in render_context:
            website_id = render_context.get("_website_id")
            with elevate():
                render_context["_section_website"] = (
                    await get_model("Website").filter(id=website_id).first() if website_id else None
                )
        return render_context["_section_website"]

    async def _render_block(self, layout_entry, render_context: dict) -> str:
        """
        Handle WebsitePageSection rendering with render-time template lookup.

        Instead of storing copied template content, we look up the template
        by identifier at render time. This allows:
        - Theme switches to work instantly without data loss
        - Template bug fixes to apply immediately
        - Themes can override base templates by providing same identifier

        User content is preserved in settings_data, which is theme-independent.
        """
        # Check if this is a WebsitePageSection (has template_identifier field)
        template_identifier = layout_entry.template_identifier
        if not template_identifier:
            # Fall back to default block rendering (for regular WebPageLayout entries)
            return await super()._render_block(layout_entry, render_context)

        env = env_ctx.get()
        WebsiteSectionTemplate = get_model("WebsiteSectionTemplate")
        Module = get_model("Module")

        # Get theme's module ID from render context (set in _build_render_context)
        theme_module_id = render_context.get("_theme_module_id")

        # Look up template by (identifier, source_module) - theme module first, then website module
        # Use elevate() to bypass permission checks for internal system queries
        # (guest users viewing public pages need access to templates)
        template_record = None
        with elevate():
            if theme_module_id:
                # Try theme's module templates first
                template_record = await WebsiteSectionTemplate.filter(
                    identifier__eq=template_identifier,
                    source_module__id__eq=theme_module_id,
                ).first()

            if not template_record:
                # Fall back to base template from website module
                website_module = await Module.filter(identifier__eq="website").first()
                if website_module:
                    template_record = await WebsiteSectionTemplate.filter(
                        identifier__eq=template_identifier,
                        source_module__id__eq=website_module.id,
                    ).first()

            if not template_record:
                # Last resort: search any module (identifiers are namespaced, e.g. ecommerce_*)
                template_record = await WebsiteSectionTemplate.filter(
                    identifier__eq=template_identifier,
                ).first()

        if not template_record:
            from fastapi import HTTPException

            section_name = layout_entry.name or template_identifier
            raise HTTPException(
                status_code=500,
                detail=f"Template '{template_identifier}' not found for section '{section_name}'",
            )

        template_content = template_record.template

        # Get settings from the page section (user's customized content) — through the one seam a
        # module may use to show a visitor different content (a page experiment's variant).
        user_settings = await self._section_settings(layout_entry, render_context)

        # Check for draft settings for this layout entry (real-time preview)
        draft_settings = {}
        if self._draft_settings and layout_entry.id:
            # Draft settings are keyed by layout_entry.id (as string from JSON)
            draft_key = str(layout_entry.id)
            if draft_key in self._draft_settings:
                draft_settings = self._draft_settings[draft_key]

        # The template's declared `schema` defaults come FIRST, and nothing else materialises
        # them for a section. `default_settings` is what a template ships as content and
        # `user_settings` is what the page has changed — so a setting whose only default lives
        # in its schema entry (`- {id: show_excerpt, type: switch, default: true}`) was simply
        # absent at render, and every such toggle read as OFF however the editor showed it.
        #
        # This is the same gap `resolve_chrome_settings` closes for headers and footers, where
        # it cost four shipped headers their `sticky` setting. Sections were never given the
        # same treatment: the base blog listing declares eight switches this way and no
        # `default_settings`, so on a page with nothing stored it dropped its own header,
        # dates, excerpts and category links — with nothing raised and the editor's panel
        # still showing them ticked.
        # schema defaults < shipped defaults < user settings < draft (preview) — with content
        # defaults dropped, so a page cannot inherit another page's words. One implementation,
        # shared with chrome: the two had drifted before.
        # `default_settings` is applied INSIDE the merge (and filtered there), so only the
        # page's own stored values are passed as the saved layer — folding the template's
        # defaults in here would smuggle the content ones back past the filter.
        settings = merge_section_settings(template_record, user_settings, draft_settings)
        # A FAQ section's questions become the page's ONE FAQPage block (web_base_template): the
        # section emits none itself, as a page may carry several and search engines want one.
        # That block was promised to "the page layer" and nothing emitted it, so every FAQ on
        # every site went without the markup that lets its answers appear in search results.
        if template_identifier == "faq":
            collect_faq_entries(settings, render_context)

        try:
            # A section that shows data its settings choose (Blog Grid's latest posts) gets it
            # here, for this section alone — never written into `settings_data`, which is the
            # page's saved content. Inside the `try`: a provider that fails is reported like a
            # template that fails, not drawn as an empty section.
            section_data = await template_record.section_data(
                await self._section_website(render_context), settings, layout_entry.page_id
            )
            section_context = {**render_context, **section_data} if section_data else render_context
            # Behaviour macros are prepended to the source so a section can CALL the shared
            # background-video / media-slot markup rather than owning a copy of it — the same
            # arrangement chrome has. An {% include %} is not available: sections are compiled
            # from a string by an environment with no loader.
            template = compile_template(template_content)
            # Pass section_id for forms and other components that need unique IDs
            section_html = template.render(settings=settings, section_id=layout_entry.id, **section_context)
            # Section templates translate explicitly via the {{ t('…') }} global (render_context).
            # Wrap in a div with data-section-id for live preview updates.
            #
            # A HERO can host an overlay header — it paints a full-bleed background, so the
            # nav belongs on top of it — while every other kind of first section has to
            # reserve the header's height or it renders underneath the nav (which is what
            # happened to every shop page). Decided here, from the category the template is
            # already registered under, so a theme gets it right by doing nothing: no class
            # to remember, no rule that depends on how a theme happens to build its hero.
            # The shell reads this marker; see `body:has(> header .fixed-top)` in the base
            # template.
            overlay_host = ""
            if template_record.category == "Hero":
                # The overlay bar's ink is read against THIS section, so the section has to say
                # which way it reads. "Auto" means "dark when the site owner put a photo behind
                # it" — the same boolean the shipped heroes already branch their own text on.
                # The shell keys off this class; it never inspects the image, which would mean
                # deciding a contrast question from a URL.
                tone = template_record.overlay_tone or "Auto"
                if tone == "Auto":
                    # Any MEDIA behind the nav makes the ground dark, not an image
                    # specifically: a hero playing a background video with no poster set is
                    # just as dark, and reading only the image put the palette's dark text
                    # over moving footage.
                    tone = (
                        "Dark"
                        if (settings.get("background_image") or settings.get("video_url"))
                        else "Light"
                    )
                overlay_host = f" ff-overlay-host ff-overlay-tone-{tone.lower()}"
            return (
                f'<div class="ff-section{overlay_host}" data-section-id="{layout_entry.id}">'
                f"{section_html}</div>"
            )
        except Exception as e:
            from fastapi import HTTPException

            section_name = layout_entry.name or "unknown"
            raise HTTPException(
                status_code=500,
                detail=f"Error rendering section '{section_name}' (template: {template_identifier}): {e}",
            )

    def _page_title(self, page, render_context: dict) -> str:
        """A page's title on a website, composed by `automatic_page_title`: "Page | Site",
        "Page | Section | Site", "Typed title | Site", or the site's own title on the home
        page. Builder pages and route-drawn pages go through this alike.
        """
        if not page:
            return render_context.get("seo_site_name") or ""
        # A route-drawn page (core's `DynamicPage`) has no row, hence no id — and only it has
        # a section. It has no slug either, so without the id test it would read as home.
        is_route_page = page.id is None
        return automatic_page_title(
            page.name,
            render_context.get("seo_site_name") or None,
            is_home=not is_route_page and not (page.slug or "").strip("/"),
            site_default_title=render_context.get("_site_default_title"),
            section=page.section if is_route_page else None,
            typed_title=page.translated("meta_title") if page.meta_title else None,
        )

    async def _render_page(self, page, rendered_blocks: list, render_context: dict) -> str:
        """
        Override to pass nav_items and website_name to the template.
        """
        try:
            env = env_ctx.get()
            WebBlock = get_model("WebBlock")
            block = await WebBlock.filter(identifier="web_base_template").first()
            if not block or not block.content:
                from fastapi import HTTPException

                raise HTTPException(
                    status_code=500,
                    detail="Base template 'web_base_template' not found. Run module update for core.",
                )
            base_template_content = block.content

            # Apply extensions from other modules (in dependency order)
            extensions = await WebBlock.filter(inherited_block=block).all()
            if extensions:
                from fullfinity.engine.template_compiler import (
                    parse_extension_directives,
                    apply_operations,
                    _get_module_order,
                )

                module_order = await _get_module_order(env.db_name)
                extensions.sort(key=lambda ext: (module_order.get(ext.module, 999), ext.id or 0))
                for ext in extensions:
                    directives = parse_extension_directives(ext.content)
                    if directives["operations"]:
                        base_template_content = apply_operations(base_template_content, directives["operations"])

            template = compile_template(base_template_content)
            # The whole render context goes in FIRST, and the named values below are layered
            # over it (defaults, and the few values derived here). Listing only named kwargs
            # meant a value `_build_render_context` put into the context — by this module or
            # any extension of it — reached the template only if someone also remembered to
            # list it here; forget, and the template's `{% if %}` quietly skipped it. That is
            # how a site's Google Analytics id and its hreflang alternates were set on every
            # page and drawn on none.
            html_output = template.render(
                render_context,
                rendered_blocks=rendered_blocks,
                page=page,
                title=render_context.get("title", page.name),
                theme_css=render_context.get("theme_css", []),
                theme_js=render_context.get("theme_js", []),
                page_js=render_context.get("page_js", []),
                module_js=render_context.get("module_js", []),
                meta_title=self._page_title(page, render_context),
                meta_description=render_context.get("meta_description"),
                og_image=render_context.get("og_image"),
                meta_keywords=render_context.get("meta_keywords"),
                canonical_url=render_context.get("canonical_url"),
                seo_noindex=render_context.get("seo_noindex", False),
                # A conversion page draws no header or footer — see `WebPage.standalone`.
                standalone=bool(getattr(page, "standalone", False)),
                og_type=render_context.get("og_type", "website"),
                seo_base_url=render_context.get("seo_base_url", ""),
                seo_site_name=render_context.get("seo_site_name", ""),
                faq_schema=faq_schema(render_context.get("faq_entries")),
                seo_url=render_context.get("seo_url"),
                seo_logo_url=render_context.get("seo_logo_url"),
                theme_variables=render_context.get("theme_variables", {}),
                # Listed for their defaults; the context itself is passed above.
                _surface=render_context.get("_surface", "web"),
                theme_identifier=render_context.get("theme_identifier"),
                nav_items=render_context.get("nav_items", []),
                website_name=render_context.get("website_name"),
                website_logo=render_context.get("website_logo"),
                website_logo_dark=render_context.get("website_logo_dark"),
                company_logo=render_context.get("company_logo"),
                company_name=render_context.get("company_name"),
                brand_name=render_context.get("brand_name"),
                header_html=render_context.get("header_html"),
                # Whether the shell pins its own <header> wrapper — see `_render_global_chrome`.
                header_sticky=render_context.get("header_sticky", False),
                footer_html=render_context.get("footer_html"),
                # Module-contributed navbar buttons (the cart). Passed for the built-in bar,
                # which is what a site that has chosen no header style renders.
                navbar_actions=await self.resolve_navbar_actions(render_context),
                is_authenticated=render_context.get("is_authenticated", False),
                user_display_name=render_context.get("user_display_name", ""),
                user_menu_items=render_context.get("user_menu_items", []),
                login_url=render_context.get("login_url", "/login"),
                supports_dark_mode=render_context.get("supports_dark_mode", False),
                now=render_context.get("now"),
                # The base template + its chrome (nav/footer/language toggle) translate via
                # {{ t('…') }} — bind the request's translate function (English/interpolated
                # fallback so a t() call can never crash a page).
                t=render_context.get("t") or (lambda s, **k: s.format(**k) if k else s),
                _language=render_context.get("_language", "en"),
                # The reader's number punctuation, for islands (window.__ffNumberLocale) —
                # the same `_locale` this page's server-side `|money` used.
                _locale=render_context.get("_locale"),
                _language_direction=render_context.get("_language_direction", "ltr"),
                _languages=render_context.get("_languages", []),
                _website_id=render_context.get("_website_id"),
                # The internal user's toolbar — emitted by this module's extension of the
                # shell (`web_base_template_ext.jinja`), so every surface drawing the shell
                # carries it, not only this render.
                toolbar_data=render_context.get("toolbar_data"),
            )

            # Expose the page's translation dict + resolved language to client-side islands
            # (window.fullfinity.t / date formatting) BEFORE any module script runs, so island
            # text can be translated (English-as-key) and dates render in the visitor's language.
            translations = render_context.get("_translations")
            page_lang = render_context.get("_language") or "en"
            # The reader's FORMATTING locale as a BCP-47 tag ("en-AU"), for an island that
            # writes a date or a number: the page language alone ("en") reads as US English.
            page_locale = (render_context.get("_format_locale") or page_lang).replace("_", "-")
            if translations is not None:
                trans_script = (
                    f"<script>window.__ffTranslations={json.dumps(translations, ensure_ascii=False)};"
                    f"window.__ffLang={json.dumps(page_lang)};"
                    f"window.__ffLocale={json.dumps(page_locale)};</script>"
                )
                if "</head>" in html_output:
                    html_output = html_output.replace("</head>", f"{trans_script}\n</head>", 1)
                else:
                    html_output = trans_script + html_output

            return html_output
        except Exception as e:
            from fastapi import HTTPException

            raise HTTPException(status_code=500, detail=f"Error rendering page '{page.slug}': {e}")

    # -------------------------------------------------------------------------
    # Mock Page Helper
    # -------------------------------------------------------------------------

    async def _render_template_page(
        self, request, page_type, website, mock_page, render_context, extra_entries=None
    ):
        """Compose an editable route-backed template page (shop / cart / product / blog) into HTML.

        The page's body is the ordered list of sections on its ``WebPage`` — the locked
        dynamic core (product grid, cart, product detail, post list, which reads the live
        ``render_context``) plus any sections the site owner arranged around it. Also wires the
        admin toolbar's Edit link to the template page and honours the page builder's live
        preview (``?preview=1&preview_token=…``) so edits show before they're saved.

        ``extra_entries`` are sections owned by the individual record this template is being
        drawn FOR, merged into the shared ones by ``order``. A template page is shared by
        construction — every product is drawn from one ``__product__`` page — and that is
        right for its structure, but one product routinely needs a band of its own (a size
        chart, an installation video). Those belong to the product, so the caller that knows
        which record it is rendering passes them; the shared layout is never altered.

        Returns the full page HTML (chrome + composed sections).
        """
        # Backstop only. By the time a template page reaches here its render context —
        # theme, brand, chrome — is already built, so loading the draft at this point can
        # only reach the sections below. The route must have called `_load_preview_state`
        # before `_build_render_context`; this call is a no-op when it did.
        await self._load_preview_state(request)

        system_page = await website.get_template_page(page_type)
        entries = await self._get_layout_entries(system_page) if system_page else []
        if extra_entries:
            # One ordered body. `order` is the only thing that positions a section, so a
            # record's own band can sit anywhere among the shared ones — after the reviews,
            # before the related products — rather than being pinned to the end. On a tie the
            # shared section wins, which keeps the template's spine stable.
            ordered = [(e.order or 0, 0, e.id or 0, e) for e in entries]
            ordered += [(e.order or 0, 1, e.id or 0, e) for e in extra_entries]
            entries = [row[3] for row in sorted(ordered, key=lambda row: row[:3])]
        rendered_sections = await self._render_blocks(entries, render_context) if entries else []

        # Point the admin toolbar's Edit button at the template page in the builder.
        # Only editUrl is set here — the route keeps ownership of pageType/pageId (e.g. the
        # product page's publish toggle acts on the Product, not on the template page) — and
        # a route that already chose its own editUrl keeps it: a product page opens the
        # builder FOR THAT PRODUCT (same layout on the canvas, the product's own settings),
        # so overwriting it here would send every product back to the shared template.
        if render_context.get("is_internal_user") and system_page:
            toolbar = dict(render_context.get("toolbar_data") or {})
            # `.get()`, not `setdefault`: the key is always present on a dynamic route's
            # toolbar and is None there, which setdefault would happily keep — leaving the
            # shop and cart pages with no Edit button at all.
            if not toolbar.get("editUrl"):
                toolbar["editUrl"] = f"/app/website/page-builder/{system_page.id}"
            render_context["toolbar_data"] = toolbar

        return await self._render_page(mock_page, rendered_sections, render_context)

    # -------------------------------------------------------------------------
    # Theme Showcase
    # -------------------------------------------------------------------------

    @route("/website/theme-showcase/{theme_module_id}", methods=["GET"], auth="public")
    async def theme_showcase(self, request: Request, theme_module_id: str):
        """
        Showcase all section templates from a theme module.
        Reads directly from filesystem - theme doesn't need to be installed.

        Example: /website/theme-showcase/website_obsidian_theme
        """
        return await self._render_theme_showcase(request, theme_module_id)

    async def _render_theme_showcase(self, request: Request, theme_module_id: str):
        """Render all section templates from a theme module's filesystem."""
        import html as _html
        import re as _re

        # Only a module identifier. The segment was echoed into the 404 page unescaped — a
        # reflected script on the app's own origin, able to call the API as a signed-in admin —
        # and joined onto a filesystem path (`..`).
        if not _re.fullmatch(r"[a-z0-9_]{1,64}", theme_module_id or ""):
            return HTMLResponse("<h1>Theme module not found</h1>", status_code=404)

        # 1. Locate theme module directory
        module_path = Path(f"fullfinity/modules/{theme_module_id}")
        if not module_path.exists():
            return HTMLResponse(f"<h1>Theme module '{theme_module_id}' not found</h1>", status_code=404)

        # 2. Load theme metadata from views/theme.json
        theme_json_path = module_path / "views" / "theme.json"
        theme_data = {}
        if theme_json_path.exists():
            with open(theme_json_path) as f:
                data = json.load(f)
                # theme.json is an array, get first item
                theme_data = data[0] if isinstance(data, list) else data

        theme_name = _html.escape(str(theme_data.get("name", theme_module_id)))
        css_files = theme_data.get("css_files", ["css/main.css"])
        js_files = theme_data.get("js_files", [])
        css_variables = theme_data.get("css_variables", {})
        supports_dark_mode = theme_data.get("supports_dark_mode", False)

        # Extract template variables from settings_schema defaults
        # Templates use theme_variables.primary, not theme_variables['--theme-primary']
        template_variables = {}
        for group in theme_data.get("settings_schema", []):
            for setting in group.get("settings", []):
                if setting.get("type") != "header" and "id" in setting:
                    template_variables[setting["id"]] = setting.get("default", "")

        # 3. Load section templates from templates/section_templates.json
        templates_json_path = module_path / "templates" / "section_templates.json"
        if not templates_json_path.exists():
            return HTMLResponse(f"<h1>No section templates found in '{theme_module_id}'</h1>", status_code=404)

        with open(templates_json_path) as f:
            templates_data = json.load(f)

        # 4. Group templates by category
        categories = {}
        for tpl in templates_data:
            if tpl.get("data_type") != "WebsiteSectionTemplate":
                continue
            cat = tpl.get("category", "Other")
            if cat not in categories:
                categories[cat] = []

            # Load template content (could be inline or file reference)
            template_content = tpl.get("template", "")
            if template_content.endswith(".jinja"):
                jinja_path = module_path / "templates" / template_content
                if jinja_path.exists():
                    with open(jinja_path) as f:
                        template_content = f.read()
                else:
                    template_content = f"<!-- Template file not found: {template_content} -->"

            categories[cat].append(
                {
                    "identifier": tpl.get("identifier"),
                    "name": tpl.get("name"),
                    "template": template_content,
                    "default_settings": tpl.get("default_settings", {}),
                    "sequence": tpl.get("sequence", 10),
                }
            )

        # Sort templates within each category by sequence
        for cat in categories:
            categories[cat].sort(key=lambda x: x["sequence"])

        # 5. Render each template
        rendered_sections = []
        for cat_name in sorted(categories.keys()):
            rendered_sections.append(self._showcase_category_header(cat_name))
            for tpl in categories[cat_name]:
                rendered_sections.append(self._showcase_render_template(tpl, template_variables))

        # 6. Build full HTML page
        return self._showcase_build_html(
            theme_name=theme_name,
            theme_module_id=theme_module_id,
            css_files=css_files,
            js_files=js_files,
            css_variables=css_variables,
            categories=categories,
            sections_html="\n".join(rendered_sections),
            supports_dark_mode=supports_dark_mode,
        )

    def _showcase_category_header(self, cat_name: str) -> str:
        """Render a category divider for the showcase."""
        slug = cat_name.lower().replace(" ", "-")
        return f"""
        <div class="showcase-category" id="cat-{slug}">
            <h2 class="showcase-category-title">{cat_name}</h2>
        </div>
        """

    def _showcase_render_template(self, tpl: dict, theme_variables: dict) -> str:
        """Render a single template with its default settings for the showcase."""
        try:
            env = install_translation_global(untrusted_environment(autoescape=True))
            # Add standard Jinja2 globals
            env.globals["range"] = range
            env.globals["len"] = len
            env.globals["enumerate"] = enumerate
            env.globals["zip"] = zip
            env.globals["dict"] = dict
            env.globals["list"] = list
            # Add Jinja2 default filters (length, join, etc.) and tests (odd, even, defined, etc.)
            env.filters.update(DEFAULT_FILTERS)
            env.tests.update(DEFAULT_TESTS)
            t = env.from_string(tpl["template"])
            html = t.render(
                settings=tpl["default_settings"],
                nav_items=[],
                website_name="Theme Showcase",
                theme_variables=theme_variables,
                now=utc_now(),
            )
            return f'''
            <div class="showcase-template" id="{tpl["identifier"]}">
                <div class="showcase-template-header">
                    <span class="showcase-template-name">{tpl["name"]}</span>
                    <code class="showcase-template-id">{tpl["identifier"]}</code>
                </div>
                <div class="showcase-template-content">
                    {html}
                </div>
            </div>
            '''
        except Exception as e:
            return Markup('<div class="showcase-error">Error rendering {}: {}</div>').format(tpl["identifier"], e)

    def _showcase_build_html(
        self,
        theme_name: str,
        theme_module_id: str,
        css_files: list,
        js_files: list,
        css_variables: dict,
        categories: dict,
        sections_html: str,
        supports_dark_mode: bool,
    ) -> HTMLResponse:
        """Build the complete showcase HTML page."""

        # CSS variables as inline style
        css_vars = "\n".join(f"      {k}: {v};" for k, v in css_variables.items())

        # Always start in light mode
        initial_theme = "light"

        # Table of contents
        toc_items = "\n".join(
            f'<a href="#cat-{cat.lower().replace(" ", "-")}">{cat} ({len(templates)})</a>'
            for cat, templates in sorted(categories.items())
        )

        # Theme CSS links - serve from module's static path
        css_links = "\n".join(f'<link rel="stylesheet" href="/{theme_module_id}/static/{f}">' for f in css_files)

        # Theme JS links
        js_links = "\n".join(f'<script type="module" src="{stamped_asset_url(f"/{theme_module_id}/static/{f}")}"></script>' for f in js_files)

        # Dark mode toggle - toggles between light and dark modes
        dark_mode_toggle = (
            """
        <button onclick="var html = document.documentElement;
            var isDark = html.getAttribute('data-theme') === 'dark';
            html.setAttribute('data-theme', isDark ? 'light' : 'dark');
            this.textContent = isDark ? 'Switch to Dark' : 'Switch to Light';"
            class="showcase-theme-toggle">Switch to Dark</button>
        """
            if supports_dark_mode
            else ""
        )

        html = f'''<!DOCTYPE html>
<html lang="en" data-theme="{initial_theme}">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{theme_name} - Template Showcase</title>
    <link rel="stylesheet" href="/core/static/src/css/bootstrap.min.css">
    <link rel="stylesheet" href="/core/static/dist/bootstrap-icons/bootstrap-icons.min.css">
    {css_links}
    <style>
      :root {{
{css_vars}
      }}
      .showcase-header {{
        position: sticky; top: 0; z-index: 1000;
        background: var(--theme-background, #fff);
        border-bottom: 1px solid var(--theme-border, #e5e5e5);
        padding: 1rem 2rem;
      }}
      .showcase-toc {{
        display: flex; gap: 1rem; flex-wrap: wrap;
        margin-top: 0.5rem;
      }}
      .showcase-toc a {{
        color: var(--theme-text, #333);
        font-size: 0.875rem;
      }}
      .showcase-category {{
        padding: 2rem;
        background: var(--theme-surface, #f5f5f5);
        border-bottom: 1px solid var(--theme-border, #e5e5e5);
      }}
      .showcase-category-title {{
        color: var(--theme-heading_color, #000);
        margin: 0;
      }}
      .showcase-template-header {{
        padding: 0.75rem 1rem;
        background: var(--theme-surface, #f5f5f5);
        border-bottom: 1px solid var(--theme-border, #e5e5e5);
        display: flex; justify-content: space-between; align-items: center;
      }}
      .showcase-template-name {{
        font-weight: 600;
        color: var(--theme-heading_color, #000);
      }}
      .showcase-template-id {{
        font-size: 0.75rem;
        color: var(--theme-text_muted, #666);
        background: var(--theme-background, #fff);
        padding: 0.25rem 0.5rem;
        border-radius: 4px;
      }}
      .showcase-error {{
        padding: 1rem; color: red; background: #fee;
      }}
      .showcase-theme-toggle {{
        padding: 0.5rem 1rem;
        border: 1px solid var(--theme-border, #e5e5e5);
        background: var(--theme-surface, #f5f5f5);
        color: var(--theme-text, #333);
        border-radius: 4px;
        cursor: pointer;
      }}
    </style>
</head>
<body style="background: var(--theme-background, #fff);">
    <div class="showcase-header">
        <div style="display: flex; justify-content: space-between; align-items: center;">
            <h1 style="margin: 0; color: var(--theme-heading_color, #000);">{theme_name}</h1>
            {dark_mode_toggle}
        </div>
        <div class="showcase-toc">{toc_items}</div>
    </div>

    {sections_html}

    <script src="/core/static/dist/js/bootstrap.bundle.min.js"></script>
    {framework_script_tags()}
    {js_links}
</body>
</html>'''
        return HTMLResponse(html)

    # -------------------------------------------------------------------------
    # Favicon
    # -------------------------------------------------------------------------

    @route("/favicon.ico", methods=["GET"], auth="public")
    async def favicon(self, request: Request):
        """
        Serve website's favicon if set, otherwise fall back to default.
        Overrides the core favicon route when website module is installed.
        """
        from fastapi.responses import FileResponse, Response

        default_favicon = os.path.join("static", "img", "favicon.png")

        try:
            website = await self._get_website_for_request(request)

            if website and website.favicon:
                env = env_ctx.get()
                Attachment = get_model("Attachment")
                attachment = await Attachment.filter(id=website.favicon).first()

                if attachment:
                    # A favicon is small and requested constantly; returned as bytes rather
                    # than a redirect so it stays one response whatever the storage backend is.
                    content = await attachment_bytes(attachment)
                    if content is not None:
                        return Response(content, media_type=attachment.mimetype or "image/x-icon")
        except Exception:
            pass  # Fall back to default on any error

        return FileResponse(default_favicon, media_type="image/png")

    # -------------------------------------------------------------------------
    # SEO: robots.txt and sitemap.xml
    # -------------------------------------------------------------------------

    def _site_base_url(self, request: Request, website=None) -> str:
        """Best public base URL (no trailing slash) for absolute links.

        Prefers the website's configured domain, then the request Host header,
        then the BASE_URL config. A bare domain is assumed https (public sites).
        """
        from fullfinity.engine.config import get_config

        if website and website.domain:
            domain = website.domain.strip().rstrip("/")
            if domain:
                if domain.startswith(("http://", "https://")):
                    return domain
                return f"https://{domain}"

        host = request.headers.get("host", "").strip()
        if host:
            # Behind a TLS-terminating proxy the app itself is reached over plain http, so
            # `request.url.scheme` says "http" for a site every visitor reaches over https. It
            # wrote http:// into the live sitemap, robots.txt and og:url, so every URL handed to
            # a search engine was a redirect. The middleware already decided whether this
            # request is https (directly or via X-Forwarded-Proto) for the cookies; this reads
            # the same answer rather than a second, wrong one.
            is_https = get_request_ctx("is_https")
            if is_https is None:
                scheme = request.url.scheme or "https"
            else:
                scheme = "https" if is_https else "http"
            return f"{scheme}://{host}"

        return (get_config("BASE_URL", "") or "").rstrip("/")

    async def _canonical_host_redirect(self, request: Request):
        """Send a visitor who arrived on an alias to the site's main domain.

        Aliases exist to be arrived at, not to be lived on: served in place, the same page
        answers on two or three hosts, and inbound links, analytics and search ranking are
        divided between them for no benefit. One 301 collapses them.

        Preview is exempt for a practical reason — the builder previews a site by
        `?website=`, from whatever host the backoffice is on, and redirecting that would
        walk the editor out of the app.

        The scheme is carried over rather than forced to https: this runs in development
        over http too, and a redirect that switches scheme there sends the developer to a
        port that isn't listening.
        """
        from fastapi.responses import RedirectResponse

        if self._preview_mode or request.query_params.get("website"):
            return None

        host = request.headers.get("host", "")
        # The site the request already resolved to — memoised, so this costs nothing.
        website = await self._get_website_for_request(request)
        if not website:
            return None

        canonical = website.canonical_redirect_host(host)
        if not canonical or await website.alias_serves_in_place(host):
            return None

        target = request.url.replace(netloc=canonical)
        return RedirectResponse(url=str(target), status_code=301, headers=REDIRECT_CACHE_HEADERS)

    async def _check_redirect(self, request: Request, path: str):
        """Return a RedirectResponse if this request should be sent somewhere else.

        Two rules, one entry point, because both callers (the website catch-all and
        `_assert_not_redirected`, which covers every app-owned path) already funnel through
        here — adding a second hook would mean remembering to call it from both, which is
        how `_check_redirect` itself came to be honoured on `/about` and ignored on `/shop`.

        The canonical-host rule runs FIRST: it is about which host serves the page, so
        applying it before a per-path rule keeps a visitor from being bounced twice.
        A website-scoped path redirect then wins for its site, otherwise a global
        (no-website) one applies. Paths match with or without a leading slash.
        """
        from fastapi.responses import RedirectResponse

        host_redirect = await self._canonical_host_redirect(request)
        if host_redirect is not None:
            return host_redirect

        WebsiteRedirect = get_model("WebsiteRedirect")
        raw = path or ""
        variants = list({raw, raw.strip("/"), "/" + raw.strip("/")})

        with elevate():
            matches = await WebsiteRedirect.filter(active=True, source_path__in=variants).all()
            if not matches:
                return None
            website = await self._get_website_for_request(request)

        website_id = website.id if website else None
        chosen = None
        for r in matches:
            if r.website_id == website_id:
                chosen = r
                break
            if r.website_id is None and chosen is None:
                chosen = r
        if chosen is None:
            return None

        dest = (chosen.destination or "/").strip()
        if not dest.startswith(("http://", "https://", "/")):
            dest = "/" + dest
        status = 301 if (chosen.redirect_type or "301") == "301" else 302
        return RedirectResponse(url=dest, status_code=status, headers=REDIRECT_CACHE_HEADERS)

    @route("/robots.txt", methods=["GET"], auth="public")
    async def robots_txt(self, request: Request):
        """Allow crawling of public pages, keep crawlers out of the app / API /
        control surfaces and the private customer portal, and point them at the
        sitemap.

        Only the internal application surfaces are disallowed here. Transactional
        storefront pages (cart, checkout, wishlist, compare) and the auth pages are
        *deliberately* left crawlable so search engines fetch them and honour their
        ``noindex`` meta tag — a robots ``Disallow`` would hide that meta and can
        leave a linked URL indexed with no content, the opposite of the intent.
        """
        from fastapi.responses import Response

        website = await self._get_website_for_request(request)
        base = self._site_base_url(request, website)

        lines = [
            "User-agent: *",
            "Disallow: /app",          # internal admin SPA
            "Disallow: /web",          # control-panel / db-selector / editor shells
            "Disallow: /api",          # JSON + API-docs surfaces
            "Disallow: /auth",         # auth POST endpoints
            "Disallow: /portal",       # private, per-customer area (login-gated)
            "Allow: /",
        ]
        if base:
            lines.append(f"Sitemap: {base}/sitemap.xml")
        return Response(content="\n".join(lines) + "\n", media_type="text/plain")

    @route("/sitemap.xml", methods=["GET"], auth="public")
    async def sitemap_xml(self, request: Request):
        """XML sitemap of the current website's published, indexable public URLs:
        CMS pages, plus blog posts and shop products when those modules exist."""
        from fastapi.responses import Response
        from xml.sax.saxutils import escape

        website = await self._get_website_for_request(request)
        base = self._site_base_url(request, website)

        urls = []  # (loc, lastmod_datetime_or_None)

        with elevate():
            # CMS pages — published and not flagged noindex. These are the website
            # module's own content; every *other* content type contributes its URLs
            # through `collect_content_sitemap_urls`, so the base never names an
            # optional module.
            WebPage = get_model("WebPage")
            # A template page (a `page_type`: the blog index, the shop, the not-found page) is
            # stored under a sentinel slug like `__blog__` that is not an address anyone visits —
            # the app that owns it lists its real route (`/blog`) itself, and the not-found page
            # has none. Listed here, they went to search engines as pages that answer 404 or say
            # noindex, and a site audit reported them as orphans.
            page_filter = (Q(published__eq=True) & Q(seo_noindex__eq=False)
                           & (Q(page_type__isnull=True) | Q(page_type="")))
            if website:
                page_filter &= Q(website__eq=website.id)
            for page in await WebPage.filter(page_filter).all():
                slug = (page.slug or "").strip("/")
                loc = f"{base}/{slug}" if slug else f"{base}/"
                urls.append((loc, page.updated_date))

            # Content modules (blog, shop, courses, help, …) each append their own
            # URLs by overriding `collect_content_sitemap_urls` (defined on the core
            # `web` base) via their own controller. The base never names an optional
            # module.
            urls.extend(await self.collect_content_sitemap_urls(website, base))

            # The languages this site publishes in. A multilingual site whose sitemap lists
            # only bare URLs tells a crawler nothing about the other languages — the pages
            # exist, are reachable at `?lang=`, and go undiscovered. The `xhtml:link`
            # alternates say the set is one page in several languages rather than several
            # pages competing with each other.
            language_codes = await self._sitemap_language_codes(website)

        xhtml_ns = ' xmlns:xhtml="http://www.w3.org/1999/xhtml"' if language_codes else ""
        parts = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"{xhtml_ns}>',
        ]
        for loc, lastmod in urls:
            parts.append("  <url>")
            parts.append(f"    <loc>{escape(loc)}</loc>")
            if lastmod:
                parts.append(f"    <lastmod>{lastmod.strftime('%Y-%m-%d')}</lastmod>")
            # Every alternate is listed on EVERY entry, including a self-reference — that
            # reciprocity is what search engines require before they will treat the set as
            # one page's translations.
            for code in language_codes:
                alternate = f"{loc}?lang={code}"
                parts.append(
                    f'    <xhtml:link rel="alternate" hreflang="{escape(code)}" '
                    f'href="{escape(alternate)}"/>'
                )
            parts.append("  </url>")
        parts.append("</urlset>")
        return Response(content="\n".join(parts) + "\n", media_type="application/xml")

    async def _sitemap_language_codes(self, website) -> list:
        """The codes to emit alternates for: the site's own languages, else every active
        one. Empty for a single-language site — one alternate pointing at itself is noise."""
        Language = get_model("Language")
        languages = await Language.filter(active=True).order_by("code ASC").all()
        if website is not None:
            await website.fetch_related("languages")
            offered = [lang for lang in (website.languages or []) if lang.active]
            if offered:
                languages = sorted(offered, key=lambda lang: lang.code or "")
        codes = [lang.code for lang in languages if lang.code]
        return codes if len(codes) > 1 else []
