# SPDX-License-Identifier: Apache-2.0
"""
WebController - Handles rendering of public web pages.

This controller can be inherited by other modules (e.g., website builder)
to customize page rendering, inject theme assets, etc.

Example extension:
    class WebControllerWebsite(Controller):
        __inherit__ = "web"

        async def _build_render_context(self, page, layout_entries, request_context):
            context = await super()._build_render_context(page, layout_entries, request_context)
            # Inject theme assets
            if hasattr(page, 'theme') and page.theme:
                context["theme_css"] = page.theme.css_files or []
                context["theme_js"] = page.theme.js_files or []
            return context
"""

from urllib.parse import urlencode, urlparse

from fullfinity.engine.utils import image_url

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment

from fullfinity.engine.base import env_ctx, get_base_url, get_config, get_model, elevate
from fullfinity.engine.controller import Controller
from fullfinity.engine.module_registry import finish_public_page, get_installed_modules, get_module_frontend_scripts
from fullfinity.engine.api.auth import authenticate_guest, get_cookie_settings
from fullfinity.engine.jinja_filters import install_translation_global, untrusted_environment


# Jinja2 environment for rendering templates. The per-request render puts a language-bound
# `t` in the CONTEXT (which shadows this global); the global is what keeps a context-less
# render — and any `{% import %}`ed macro, which never sees the caller's context — working.
#
# Autoescaped: the page shell prints the site name, page title, nav labels, the signed-in
# user's name — all text that someone other than the developer typed. Pre-rendered HTML (the
# blocks, header, footer) is passed in as markup and printed with `|safe`.
jinja_env = install_translation_global(untrusted_environment(autoescape=True))

# Composed WebBlock cache: db_name → {identifier: source with every installed module's
# patches applied}. Cleared by `invalidate_web_template_cache()` when a module is installed
# or removed, since that changes which patches compose.
#
# Keyed by DATABASE, because one worker serves many of them. Composition depends entirely on
# what is installed, which is a property of the database and not of the process — an
# identifier-only key served the first database to warm it to every other one, so a tenant
# with the shop installed put a cart in the header of a tenant who had never installed it
# (visible on the login page, which draws in this same shell).
_composed_block_cache: dict[str, dict[str, str]] = {}


def invalidate_web_template_cache(db_name: str = None):
    """Forget the composed templates — call after installing or removing a module.

    Which extensions compose depends on what is installed, so the cached result is wrong the
    moment that changes. One call clears every composed block rather than each install hook
    having to know the list (the cart's contribution block was added long after the three
    hooks that reset the base template, and would have been missed).

    Clears one database, or every database when `db_name` is None. This is a LOCAL flush —
    it reaches only the calling worker. Peers pick the change up from the durable cache
    version, which `db.py` reads on every request and which flushes this cache alongside the
    model registry it already rebuilds.
    """
    if db_name is None:
        _composed_block_cache.clear()
    else:
        _composed_block_cache.pop(db_name, None)


async def compose_web_block(identifier: str) -> str:
    """A WebBlock's content with every installed module's extensions applied, in dependency
    order. Returns None when no such block exists, so a caller can decide whether that is
    fatal (the base template) or simply nothing to render.
    """
    env = env_ctx.get()
    WebBlock = get_model("WebBlock")
    block = await WebBlock.filter(identifier=identifier).first()
    if not block or not block.content:
        return None
    content = block.content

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
                content = apply_operations(content, directives["operations"])

    return content


async def get_base_template() -> str:
    """Get the base HTML template content from DB (cached in memory, per database).

    Fetches the web_base_template WebBlock and applies any extensions
    (other WebBlocks with inherited_block pointing to it).
    """
    cache = _composed_block_cache.setdefault(env_ctx.get().db_name, {})
    if "web_base_template" not in cache:
        content = await compose_web_block("web_base_template")
        if content is None:
            raise HTTPException(
                status_code=500,
                detail="Base template 'web_base_template' not found. Run module update for core.",
            )
        cache["web_base_template"] = content
    return cache["web_base_template"]


class DynamicPage:
    """The page a route renders when there is no ``WebPage`` row behind it.

    A shop product, a blog post, the checkout, a survey — each is a real public page drawn
    on the shared shell, but its content comes from its own model rather than from the page
    builder. ``_build_render_context`` is an extension point: ANY module may override it and
    read page attributes it knows about, so "what a page-like object must answer" is a
    contract, and this class is its single definition.

    It used to be five near-identical private shims (one per dynamic route), which meant a
    new attribute on the contract silently broke whichever ones nobody remembered to update
    — a `translated()` added for per-record SEO translation took out the storefront exactly
    that way, and a checkout shim quietly set `noindex` where the renderer reads
    `seo_noindex`, leaving checkout pages indexable. One definition, one place to extend.

    ``__getattr__`` returns None for anything not declared, so a module reading an attribute
    this contract has never heard of degrades to "unset" instead of a 500 — the template
    guards (``if page and page.x``) then simply skip it.
    """

    def __init__(
        self,
        name,
        *,
        website=None,
        slug="",
        section=None,
        meta_title=None,
        meta_description=None,
        meta_keywords=None,
        og_image=None,
        canonical_url=None,
        seo_noindex=False,
    ):
        self.website = website
        self.name = name
        self.slug = slug
        # The app section the page sits in ("Help Center" for an article, the course for a
        # lesson) — the middle of "Page | Section | Site". See `WebController._page_title`.
        self.section = section
        # A title someone TYPED (a product's, a post's SEO title), which replaces the name in
        # the composed title. Left blank, the name is used. It used to default to the page's
        # name, which looked like a typed title, and typed titles were shown as written — so
        # these pages never got the site name a builder page gets ("Help Center" beside
        # "Login | Site"). Composed by `WebController._page_title`.
        self.meta_title = meta_title
        self.meta_description = meta_description
        self.meta_keywords = meta_keywords
        self.og_image = og_image
        self.canonical_url = canonical_url
        self.seo_noindex = seo_noindex
        # Never a builder page, never a core system page, always visible.
        self.id = None
        self.published = True
        self.is_system = False
        self.custom_js = None

    def translated(self, field_name, lang=None):
        """The display accessor a persisted page carries, for the prose SEO fields.

        A dynamic page has no row and so no translations blob: its route already resolved
        these into the reader's language (``product.translated("name")``), so the answer is
        what this object was handed. Declared here so the render pipeline can call it
        uniformly on a ``WebPage`` record and on this.
        """
        return {
            "name": self.name,
            "meta_title": self.meta_title,
            "meta_description": self.meta_description,
            "meta_keywords": self.meta_keywords,
        }.get(field_name)

    def __getattr__(self, _name):
        return None


class WebController(Controller):
    """
    Controller for rendering public web pages.

    Override points for extending modules:
    - _get_page: Customize how pages are fetched
    - _get_layout_entries: Customize how layout/blocks are fetched
    - _build_render_context: Add theme CSS/JS, custom variables
    - _render_block: Customize individual block rendering
    - _render_page: Customize final page assembly
    - _build_response: Customize response headers/cookies
    """

    _name = "web"

    async def collect_content_sitemap_urls(self, website, base):
        """Sitemap contribution seam — the terminal of the `super()` chain.

        Defined on the core `web` base (the BACK of the composed MRO) so content
        modules can override it in their own `web` controller, append their public
        URLs, and call ``super()`` — the chain bottoms out here returning ``[]``.
        The base website module's ``sitemap_xml`` emits the CMS pages and then
        ``urls.extend(await self.collect_content_sitemap_urls(...))``; every other
        content type (blog, shop, courses, help, third-party) contributes here, so
        the base never names an optional module. Returns ``(loc, lastmod)`` tuples.
        """
        return []

    # -------------------------------------------------------------------------
    # Main Entry Points (called by web_page_router, NOT decorated with @route)
    # -------------------------------------------------------------------------
    # NOTE: These methods are NOT decorated with @route because the catch-all
    # routes must be registered LAST (after API routes). The web_page_router
    # in engine/web_page.py handles the route registration and delegates here.

    async def root(self, request: Request):
        """Root route - redirect to /app by default."""
        return RedirectResponse(url="/app")

    async def render_page(self, request: Request, path: str = "login"):
        """
        Render a webpage dynamically based on its slug and layout.
        """
        path = path.rstrip("/")

        # Serving a public CMS page (e.g. /login) is a PUBLIC operation: the viewer is often
        # anonymous (or a non-internal user), so the render must NOT require them to hold
        # WebPage/WebPageLayout/block ACL — it would 500 the login page, as it did. Run the whole
        # render elevated. Access control is the page's own published/is_system filters inside
        # _get_page (an unpublished page is never resolved → 404) plus the empty-render 404 below,
        # NOT the viewer's model ACL. Same public-render posture as the portal / attendance page.
        from fullfinity.engine.base import elevate

        with elevate():
            # Handle database selection/validation
            db_result = await self._handle_database_selection(request, path)
            if db_result is not None:
                return db_result

            # Get request context (db info, etc.)
            request_context = await self._get_request_context(request, path)

            # Fetch page and layout
            page = await self._get_page(path)
            if not page:
                raise HTTPException(status_code=404, detail=f"Page '{path}' not found")

            layout_entries = await self._get_layout_entries(page)
            if not layout_entries:
                # A page with no sections is two different situations, and only one of them is
                # ours. A SYSTEM page (login) ships its layout with the module, so an empty one
                # means the install is broken — say so loudly, to us. A content page with no
                # sections is a page nobody has built yet: it has nothing to show the public,
                # which is the same answer as the all-blocks-empty case below, not a server
                # error. It used to 500 either way, so a fresh non-demo install of the website
                # module answered its own root URL with an error JSON.
                if page.is_system:
                    raise HTTPException(status_code=500, detail=f"No layout defined for page '{path}'")
                raise HTTPException(status_code=404, detail=f"Page '{path}' not found")

            # Build render context (theme assets, variables, etc.)
            render_context = await self._build_render_context(page, layout_entries, request_context)

            # Render blocks
            rendered_blocks = await self._render_blocks(layout_entries, render_context)

            # If all blocks rendered empty, the page requires a module that isn't installed
            if not any(block.strip() for block in rendered_blocks):
                raise HTTPException(status_code=404, detail=f"Page '{path}' not found")

            # Render final page
            html_content = await self._render_page(page, rendered_blocks, render_context)

            # Build and return response
            return await self._build_response(request, html_content, request_context)

    # -------------------------------------------------------------------------
    # Database Selection (can be overridden but usually not needed)
    # -------------------------------------------------------------------------

    def _same_path_redirect(self, request: Request, path: str, drop: tuple = ()):
        """`/path` with this request's query string carried over, minus `drop`.

        A public URL is frequently authorised by something IN its query string — a
        checkout token, a payment link's token. Bouncing a first-time visitor to the bare
        path to plant the `db` cookie throws that away, and the page they land on then
        refuses them for a reason neither they nor the sender can see.
        """
        query = urlencode([(k, v) for k, v in request.query_params.multi_items() if k not in drop])
        return RedirectResponse(url=f"/{path}?{query}" if query else f"/{path}", status_code=303)

    async def _handle_database_selection(self, request: Request, path: str):
        """A redirect Response if the visitor must be sent somewhere before this page, else None.

        The decision is the engine's `public_db_bounce` — one answer for every public surface, so
        a cookie-less visit (a search-engine crawler's, every time) is served rather than bounced
        to plant a cookie. Kept as a method so a controller extension can still wrap it.
        Stores available_dbs on self for reuse by _get_request_context.
        """
        from fullfinity.engine.web_page import public_db_bounce

        response, self._available_dbs = await public_db_bounce(request, path)
        return response

    async def public_chrome_context(self) -> dict:
        """Everything the shared header and footer need, for any public surface.

        Returned together on purpose: the pieces are individually forgettable, and forgetting
        one is silent. The portal used to resolve the company LOGO itself and never the name,
        so its footer rendered a bare "© <year>" with nothing owning the copyright. One call
        means a surface cannot pick up half the chrome, and a new field added here reaches
        every surface at once.

        Company is read under elevate() off the primary record rather than `env.company`: a
        public or token-authenticated visitor has no company in context, and page chrome must
        never be the thing that fails a render.
        """
        context = {
            "site_name": "",
            "company_logo": "",
            "company_phone": "",
            "company_email": "",
            "show_attribution": False,
        }
        try:
            with elevate():
                company = await get_model("Company").filter().order_by("id ASC").first()
                if company:
                    context["site_name"] = company.name or ""
                    if company.image:
                        context["company_logo"] = image_url(company.image, 256)
                    # Contact details, for chrome that puts them on screen — a header with a
                    # phone number is only worth having if the number is the real one on a
                    # site nobody has configured yet. A header setting overrides it.
                    context["company_phone"] = company.phone or ""
                    context["company_email"] = company.email or ""
        except Exception:
            pass

        # Attribution is never decided here: the shared chrome cannot tell WHICH surface it
        # is drawing. Every controller that serves a public page composes into one class per
        # database, so a class attribute read off `self` answers for all of them at once —
        # with the portal installed, `shows_attribution` resolved True for website pages too,
        # and a free-edition customer's own site carried our stamp. A surface that IS our
        # product UI calls `attribution_context()` and puts the answer on its own context;
        # everything else is left False, which is the direction an omission must fail in.
        return context

    async def attribution_context(self) -> dict:
        """Free-edition attribution for a surface that opts in — the portal, today.

        Returns both keys the base template reads, resolved to a SINGLE boolean rather than
        handing the template a licence flag to negate. An undefined variable is falsy in
        Jinja, so a template-side `not is_enterprise` evaluates TRUE when the verdict was
        never supplied — stamping a PAYING customer on any surface that forgot to pass it.
        Doing the AND here makes every omission (and any error below) fail closed instead: at
        worst a free install goes unstamped, never a licensed one wrongly stamped.

        Called by the surface rather than read off the controller, because one composed class
        serves the portal AND the customer's own website, so `self` cannot tell them apart.
        """
        try:
            from fullfinity.engine.base import enterprise_licensed

            licensed = await enterprise_licensed()
        except Exception:
            licensed = True
        return {"is_enterprise": licensed, "show_attribution": not licensed}

    async def _get_request_context(self, request: Request, path: str) -> dict:
        """
        Build request context dict with db info and other request-level data.
        Can be extended to add more context.
        """
        from fullfinity.engine.web_page import _request_db

        current_db = _request_db(request)   # cookie, or the database the request resolved to
        show_dbs_enabled = get_config("SHOW_DBS")
        available_dbs = getattr(self, "_available_dbs", None)
        if available_dbs is None:
            from fullfinity.engine.api.database import get_filtered_databases

            available_dbs = await get_filtered_databases()

        return {
            "path": path,
            "current_db": current_db,
            "available_dbs": available_dbs,
            "show_dbs_enabled": show_dbs_enabled,
            "request": request,
        }

    # -------------------------------------------------------------------------
    # Page & Layout Fetching (override to customize queries)
    # -------------------------------------------------------------------------

    async def _get_page(self, path: str):
        """
        Fetch a WebPage by its slug.
        Override to add custom filtering, prefetching theme, etc.
        """
        return await get_model("WebPage").filter(slug=path).first()

    async def _get_layout_entries(self, page):
        """
        Fetch layout entries (blocks) for a page.
        Override to customize block fetching, ordering, filtering by theme, etc.
        """
        return await get_model("WebPageLayout").filter(page=page).prefetch_related("block").order_by("order ASC").all()

    # -------------------------------------------------------------------------
    # Render Context (primary extension point for themes)
    # -------------------------------------------------------------------------

    def _create_dynamic_page(self, name, **kwargs):
        """A page-like object for a route that has no ``WebPage`` row (see `DynamicPage`).

        Available on every controller that inherits ``web``, so a dynamic route never
        declares its own stand-in — which is what kept the contract in one piece.
        """
        return DynamicPage(name, **kwargs)

    def _page_title(self, page, render_context: dict) -> str:
        """The one answer to "what is this page's browser-tab title?" — for a builder page and
        a route-drawn one alike.

        Asked at RENDER time (by `_render_page`), so a route that renames its page after
        building the context (a help article, once the article is read) still gets it right.
        Core has no website and so no site name: a page's own title, else its name. The
        website module overrides this to ask `Website.page_title`, the site's composition.
        No route writes ``meta_title`` into the context itself — pinned by
        ``core/tests/test_page_title_composed_once.py``.
        """
        if not page:
            return ""
        # Only a route-drawn page (`DynamicPage`, no row, hence no id) can carry a typed title
        # here: on a `WebPage` RECORD `meta_title` is a website field, absent until the Website
        # app is installed — and with it installed, its override answers instead of this one.
        # Reading it off a record crashed every core page, sign-in included, on a fresh install.
        if page.id is None and page.meta_title:
            return page.translated("meta_title")
        return page.name or ""

    async def _group_names(self) -> list:
        """The identifiers of every group the current user holds.

        The cached access registry is the read path for group membership; the ORM read
        is a fallback for the case where the registry entry is genuinely empty (a user
        created moments ago, a worker whose registry has not been built yet).
        """
        env = env_ctx.get()
        group_names = list(env.user_data.get("group_names", []) or [])
        if group_names or not env.user:
            return group_names

        try:
            with elevate():
                await env.user.fetch_related("groups")
                return [g.identifier for g in (env.user.groups or [])]
        except Exception:
            return []

    async def _build_render_context(self, page, layout_entries, request_context: dict) -> dict:
        """
        Build the context dict passed to templates.

        This is the PRIMARY EXTENSION POINT for theme modules.
        Override to inject theme_css, theme_js, CSS variables, etc.

        Example override in website module:
            async def _build_render_context(self, page, layout_entries, request_context):
                context = await super()._build_render_context(page, layout_entries, request_context)
                if hasattr(page, 'theme') and page.theme:
                    await page.fetch_related('theme')
                    context['theme_css'] = page.theme.css_files or []
                    context['theme_js'] = page.theme.js_files or []
                return context
        """
        path = request_context["path"]
        current_db = request_context["current_db"]
        show_dbs_enabled = request_context["show_dbs_enabled"]
        available_dbs = request_context["available_dbs"]

        # Get module JS files for installed modules (in dependency order)
        installed_modules = get_installed_modules(current_db) if current_db else {"core"}
        # Page-wide scripts are tags; island-only ones load when the page draws their islands.
        module_js, island_scripts = get_module_frontend_scripts(installed_modules)

        # User-menu items for the base-template auth dropdown. Each owning module
        # contributes its own entries here (never hardcoded in the template), so
        # there is no dead link when that module isn't installed. The `portal`
        # module owns the account page. Logout itself is a core route (/web/logout).
        user_menu_items = []
        # An internal user browsing the public side needs an obvious way back into the app.
        # The website's floating toolbar carries one too, but it is easy to miss — and the
        # account menu is where people look for "where do I go from here". First, because
        # for staff it is the destination that matters most.
        if "core_internal" in await self._group_names():
            user_menu_items.append({"label": "Go to Workspace", "url": "/app", "icon": "bi bi-grid-3x3-gap"})
        if "portal" in installed_modules:
            user_menu_items.append({"label": "My Account", "url": "/portal", "icon": "bi bi-grid"})

        # Where the header's "Sign in" points. A module owning a public sign-in surface takes it
        # over WHILE THE VISITOR IS INSIDE THAT SURFACE, and nowhere else.
        #
        # Keying it on installation alone was wrong: an instance runs a marketing site, a customer
        # portal and a store from one website, so installing the store told every visitor of all
        # three to "use your Fullfinity ID to buy and download apps" — which is nonsense to
        # somebody trying to reach their invoices. A module is not entitled to the whole site's
        # sign-in link by virtue of being present.
        login_url = "/login"
        store_path = "/" + str(path or "").lstrip("/")
        if "apps_store" in installed_modules and (store_path == "/apps" or store_path.startswith("/apps/")):
            login_url = "/apps/signin"
            # The same reasoning for the account menu: a store visitor's purchases and their
            # publisher dashboard are reached from it while they are in the store.
            user_menu_items.append({"label": "My Purchases", "url": "/portal/apps/purchases", "icon": "bi bi-bag"})
            user_menu_items.append({"label": "Developer Dashboard", "url": "/portal/apps/developer", "icon": "bi bi-code-square"})

        chrome = await self.public_chrome_context()
        site_name = chrome["site_name"]
        company_logo = chrome["company_logo"]

        context = {
            # Auth-dropdown menu items (contributed per installed module)
            "user_menu_items": user_menu_items,
            # Where the header "Sign in" link points (overridable per installed module).
            "login_url": login_url,
            # Minimal-header branding fallbacks (a website theme overrides these)
            "site_name": site_name,
            "company_logo": company_logo,
            # For chrome that shows contact details (the service-business header's phone).
            "company_phone": chrome["company_phone"],
            "company_email": chrome["company_email"],
            "show_attribution": chrome["show_attribution"],
            # Which surface is rendering, stamped onto <body> as ff-surface-<name>. Taken
            # from the controller's own name so a new surface labels itself; it is what lets
            # a boxed theme opt one surface out without knowing anything about it.
            "_surface": self._name or "web",
            "theme_identifier": None,
            # Theme assets - empty by default, populated by website module
            "theme_css": [],
            "theme_js": [],
            "page_js": page.custom_js if hasattr(page, "custom_js") and page.custom_js else [],
            # Module JS files (loaded in dependency order)
            "module_js": module_js,
            "island_scripts": island_scripts,
            # Which modules this page was composed for: `finish_public_page` reads their
            # island placeholders when the page is done (engine/island_placeholders.py).
            "_installed_modules": installed_modules,
            # Page info
            "page": page,
            "title": page.name,
            # Core system pages (login, …) are kept out of search results even when
            # the website module (which adds the richer seo_noindex field) isn't
            # installed. is_system is a core WebPage field, always present here.
            "seo_noindex": bool(page.is_system),
            # Request context
            "path": path,
            "current_db": current_db,
            "show_dbs_enabled": show_dbs_enabled,
            "available_dbs": available_dbs,
        }

        # Special handling for login page - show db badge if multiple dbs
        if path == "login":
            show_db_badge = show_dbs_enabled and len(available_dbs) > 1
            context["show_db_badge"] = show_db_badge
            context["current_db_display"] = current_db if show_db_badge else None

        # Translation callable for the base template and every block ({{ t('…') }}).
        # The base template (web_base_template.jinja) references t() directly, so it MUST
        # be provided or the render raises "'t' is undefined" (which broke login on any DB
        # whose stored template is current). Public/guest render, so language comes from
        # the website_language cookie, defaulting to English (identity translator).
        context["t"] = await self._get_translator(request_context)

        return context

    async def _get_translator(self, request_context: dict):
        """Build the ``t()`` callable injected into the base template and every block.

        Public/guest render: the language comes from the ``website_language`` cookie (the
        same selector cookie the portal/website use), defaulting to English — for which the
        translations map is empty and ``t`` returns the source text unchanged. Never raises:
        any translation-load failure falls back to the identity translator so the page still
        renders (the base template's ``t()`` calls must always resolve)."""
        from fullfinity.engine.jinja_filters import create_translate_function

        translations = {}
        try:
            request = request_context.get("request")
            lang_cookie = request.cookies.get("website_language") if request else None
            if lang_cookie and lang_cookie != "en":
                from fullfinity.engine.utils import get_cached_translations

                selected = await get_model("Language").filter(code=lang_cookie, active=True).first()
                if selected:
                    translations = await get_cached_translations(env_ctx.get(), selected.code)
        except Exception:
            translations = {}
        return create_translate_function(translations)

    # -------------------------------------------------------------------------
    # Block Rendering (override for custom block types)
    # -------------------------------------------------------------------------

    async def _render_blocks(self, layout_entries, render_context: dict) -> list:
        """Render all blocks in the layout."""
        rendered_blocks = []
        for entry in layout_entries:
            rendered = await self._render_block(entry, render_context)
            rendered_blocks.append(rendered)
        return rendered_blocks

    async def _render_block(self, layout_entry, render_context: dict) -> str:
        """
        Render a single block.
        Override to handle custom block types, section schemas, etc.
        """
        block = layout_entry.block
        if not block:
            # Block is None - this layout entry may require an extension module
            # (e.g., website module uses 'section' instead of 'block').
            # Skip rendering if no block is available.
            return ""

        custom_settings = layout_entry.custom_settings or {}

        try:
            # Use the block's content as the Jinja2 template
            block_template = jinja_env.from_string(block.content)

            # Merge default and custom settings
            block_context = {**block.default_settings, **custom_settings}

            # Add login-specific context
            if render_context.get("path") == "login":
                block_context["current_db"] = render_context.get("current_db_display")
                block_context["login"] = await self._login_card(render_context)
            elif render_context.get("path") == "signup":
                # The page says signup is off instead of offering a form the server refuses.
                block_context["signup_open"] = bool(
                    await get_model("Configuration").get_config("allow_signup"))

            # Render the block (t() available for {{ t('…') }} in block content)
            return block_template.render(settings=block_context, t=render_context.get("t"))
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Error rendering block '{block.identifier}': {e}",
            )

    async def _login_card(self, render_context: dict) -> dict:
        """What the sign-in card says about WHERE it signs in: the company and the install's
        address, plus any line a module adds under the form.

        One person can have several sign-ins that all draw this same page — their employer's
        install, a client's, a hosting account — and an unnamed card cannot tell them which one
        they are looking at. The address is the install's public one (`get_base_url`), the same
        one the invitation email names, so the email and the page read alike."""
        base = await get_base_url()
        return {
            # The website's company when a site is drawing the page, else the install's own.
            "siteName": render_context.get("company_name") or render_context.get("site_name") or "",
            "siteAddress": urlparse(base).netloc if base else "",
            "notice": await self._login_notice(),
            # Offered only when self-registration is on (Settings -> Allow User Signup).
            "signupUrl": "/signup" if await get_model("Configuration").get_config("allow_signup") else None,
        }

    async def _login_notice(self) -> dict | None:
        """A line a module adds under the sign-in form — ``{"text", "linkLabel", "linkUrl"}`` —
        or None. For an install whose sign-in is easily mistaken for another one (a hosting
        provider's account page, beside the workspaces it hosts, each with its own sign-in), this
        is where the page says so. None here; an extension of this controller answers it."""
        return None

    # -------------------------------------------------------------------------
    # Page Rendering (override for custom base templates)
    # -------------------------------------------------------------------------

    async def _chrome_context(self, context: dict, request_context: dict) -> None:
        """Contribute context the HEADER needs, before the header is rendered.

        A module that contributes a button to the `navbar_actions` block usually needs a
        variable to draw it with, and `_build_render_context` is the wrong place to set one:
        the chrome header renders *inside* that call, and an extension's own code runs after
        its `super()` returns. So a variable assigned the obvious way is undefined at the
        moment the header asks for it, the button renders in its "nothing to show" branch,
        and the result is memoised — leaving the control present on the fallback bar (built
        later, with a full context) and missing from every chosen header style. That is
        exactly how the currency picker went absent from all four.

        Override this instead. It runs before the header, on every page, whether or not the
        site has chosen a header style. Assign into `context`; return nothing.
        """
        return None

    async def render_not_available(self, request: Request):
        """The portal's "This page isn't available" for a refused navigation under /portal, as
        a 404 response — or None when no portal is installed to draw it. The portal answers;
        `render_not_found_page` (engine/web_page.py) is the one caller and chooses between it,
        the website's 404 and the standalone page."""
        return None

    async def portal_frame(self, render_context: dict) -> str:
        """How the customer portal is framed on this site: "Website" (the site's own header and
        footer around it) or "App" (the portal's compact header, no marketing footer).

        A site's choice, so the module that owns sites answers it (website: a setting on the
        Website record). Without one there is no site chrome to keep, and the portal keeps the
        built-in bar every public page falls back to."""
        return "Website"

    async def portal_header_chrome(self, render_context: dict) -> dict:
        """The pieces of the site header that the portal's app header draws, as markup:

            brand     the site's brand (logo, its dark-mode twin, or the name), leading to the
                      website's home — the app header's way back to the site
            controls  the language picker, the mode switch and the account menu, as `<li>`
                      items — the app header supplies the list and the layout

        They are the site's own, so the module that draws the site's header answers this too
        (website: its shared chrome macros) — the portal keeps no copies of them to drift from
        the site's. Asked only when `portal_frame` answers "App", which without that module it
        never does; empty markup otherwise."""
        return {"brand": "", "controls": ""}

    async def help_center_url(self) -> str | None:
        """Where a signed-in customer finds help, for the help button of a surface that has one
        (the portal's app header) — or None, and no button is drawn. A module that publishes a
        help center answers it."""
        return None

    async def navbar_actions(self, render_context: dict) -> list:
        """The controls installed modules put in the site header — as DATA, not markup.

        A module contributes WHAT the control is; the header decides how it looks. Each entry:

            key        stable identifier, for ordering and for a theme that wants to single one out
            label      human text — the accessible name, and the tooltip
            icon       a Lucide name, drawn by the `lucide()` global every template already has
            url        where it goes (every control is a destination; see below)
            text       optional short text beside the icon (a currency code)
            component  optional island that takes over once JavaScript runs
            props      that island's props
            sequence   lower first

        It used to be the other way round: a module rendered finished markup into a Jinja block
        and every header pasted the string in. That markup carried `nav-item`, `ms-2`, `nav-link`
        — Bootstrap classes that only lay out inside `ul.navbar-nav` — so a theme whose header is
        not a Bootstrap navbar had to build a list it did not want and then write CSS to undo the
        spacing and type it had been handed. Every such theme undid it differently, which is why
        the cart looked like a different control in each one, and a theme author who did not know
        to do it got bullet points floating over the bar.

        `url` is required rather than optional, and an island is layered ON TOP of the link, not
        instead of it: the markup works before hydration and with no JavaScript at all, which is
        what makes a cart middle-clickable and a currency picker crawlable.

        Contribute by overriding this and appending to `super()`'s result. This is the CHAIN,
        and it builds a fresh list on every call — callers wanting the resolved list want
        `resolve_navbar_actions`, which memoises it on the context.
        """
        return []

    async def resolve_navbar_actions(self, render_context: dict) -> list:
        """The composed action list for this render, resolved once and reused.

        Memoised here rather than inside `navbar_actions` itself, because a memo that lives on
        the chain is read by the extensions THROUGH `super()` — so the second call handed
        ecommerce back the list it had already appended its cart and wishlist to, and it
        appended them again. The header renders before the page and both ask, so every page of
        a site with a storefront drew two carts and two hearts.

        The memo therefore has to sit OUTSIDE the chain: `navbar_actions` composes, this caches
        what it composed. Cached under the `navbar_actions` key because the chrome and base
        templates render with `**render_context` and read it by that name.
        """
        if "navbar_actions" not in render_context:
            render_context["navbar_actions"] = await self.navbar_actions(render_context)
        return render_context["navbar_actions"]

    async def _render_page(self, page, rendered_blocks: list, render_context: dict) -> str:
        """
        Render the final HTML page with base template.
        Override to use a different base template, add custom sections, etc.
        """
        try:
            base_template_content = await get_base_template()
            navbar_actions = await self.resolve_navbar_actions(render_context)
            template = jinja_env.from_string(base_template_content)
            # The whole render context first, named values layered over it — see the website
            # controller's `_render_page`: a value set in the context must not depend on
            # someone also listing it here to reach the template.
            html = template.render(
                render_context,
                t=render_context.get("t"),
                navbar_actions=navbar_actions,
                rendered_blocks=rendered_blocks,
                page=page,
                title=render_context.get("title", page.name),
                theme_css=render_context.get("theme_css", []),
                theme_js=render_context.get("theme_js", []),
                page_js=render_context.get("page_js", []),
                module_js=render_context.get("module_js", []),
                user_menu_items=render_context.get("user_menu_items", []),
                login_url=render_context.get("login_url", "/login"),
                nav_items=render_context.get("nav_items", []),
                is_authenticated=render_context.get("is_authenticated", False),
                user_display_name=render_context.get("user_display_name", ""),
                site_name=render_context.get("site_name", ""),
                company_logo=render_context.get("company_logo", ""),
                header_html=render_context.get("header_html"),
                header_sticky=render_context.get("header_sticky", False),
                footer_html=render_context.get("footer_html"),
                supports_dark_mode=render_context.get("supports_dark_mode", False),
                meta_title=self._page_title(page, render_context),
                meta_description=render_context.get("meta_description"),
                og_image=render_context.get("og_image"),
                seo_noindex=render_context.get("seo_noindex", False),
                # A conversion page draws no header or footer — see `WebPage.standalone`.
                standalone=bool(getattr(page, "standalone", False)),
                theme_variables=render_context.get("theme_variables", {}),
                # Stamped onto <body>; listed for its default.
                _surface=render_context.get("_surface", "web"),
                theme_identifier=render_context.get("theme_identifier"),
                # The reader's number punctuation, handed to islands (window.__ffNumberLocale)
                # so a figure they redraw matches the server's own `|money` on this page.
                _locale=render_context.get("_locale"),
            )
            return finish_public_page(html, render_context)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Error rendering page '{page.slug}': {e}")

    # -------------------------------------------------------------------------
    # Response Building (override for custom headers/cookies)
    # -------------------------------------------------------------------------

    async def _build_response(self, request: Request, html_content: str, request_context: dict):
        """
        Build the final HTTP response.
        Override to add custom headers, cookies, caching, etc.
        """
        # A message a form's redirect queued for this page ("Your comment is awaiting
        # review") — shown here, once, as the site's toast. See engine/page_toast.py.
        from fullfinity.engine.page_toast import clear_toast, take_toast

        html_content, toast_consumed = take_toast(request, html_content)
        response = HTMLResponse(content=html_content)
        if toast_consumed:
            clear_toast(response)
        # Server-rendered pages vary by auth (the header shows "Sign in" vs the account menu)
        # and this method sets per-session auth cookies below, so the response must never be
        # browser- or proxy-cached — otherwise a normal refresh serves a stale (or a different
        # user's) page. Without this, a heuristically-cached blank/older render was served on a
        # soft refresh while a hard refresh (cache bypass) worked — the classic symptom.
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "Cookie"
        cookie_settings = get_cookie_settings()
        db_cookie_settings = {k: v for k, v in cookie_settings.items() if k != "httponly"}
        current_db = request_context["current_db"]

        # If no token found in cookies, authenticate as guest user
        if not request.cookies.get("access_token"):
            token = await authenticate_guest()
            response.set_cookie("access_token", value=token["access_token"], **cookie_settings)
            response.set_cookie("refresh_token", value=token["refresh_token"], **cookie_settings)
            response.set_cookie("db", value=current_db, **db_cookie_settings)

        return response
