"""
WebControllerWebsite - Extends WebController with theme support.

This controller inherits from WebController (core module) and adds:
- Multi-website domain routing
- Theme CSS/JS injection (from Website model)
- Section schema-based rendering
- Theme CSS variables
- Real-time preview with draft settings (via URL param)
"""

import base64
import json
import os
from datetime import datetime

from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment
from jinja2.defaults import DEFAULT_FILTERS, DEFAULT_TESTS

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.models import elevate
from fullfinity.engine.jinja_filters import (
    date_filter_default,
    create_translate_function,
    load_translations_for_language,
    auto_translate,
)


# Jinja2 environment for rendering templates
jinja_env = Environment()
jinja_env.filters["date"] = date_filter_default

# Compiled template cache: content hash → compiled Template object.
# Jinja2 Template objects are immutable and thread-safe for rendering.
# Keyed by content hash so changes auto-invalidate (new content = new hash).
_compiled_templates = {}


def _get_compiled_template(source):
    """Get a compiled Jinja2 template, caching by content hash."""
    key = hash(source)
    compiled = _compiled_templates.get(key)
    if compiled is None:
        compiled = jinja_env.from_string(source)
        _compiled_templates[key] = compiled
    return compiled


class _DraftLayoutEntry:
    """
    Lightweight object to represent a draft section that hasn't been saved yet.
    Mimics the interface of WebsitePageSection for rendering purposes.
    """

    def __init__(self, id, name, template_identifier, settings_data, order, position):
        self.id = id
        self.name = name
        self.template_identifier = template_identifier
        self.settings_data = settings_data
        self.order = order
        self.position = position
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
    2. Match Host header to Website.domain field
    3. Fall back to default website (is_default=True)
    4. Fall back to first active website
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

    async def render_page(self, request: Request, path: str = "login"):
        """
        Override to store request, parse preview draft settings, and handle
        preview mode for unpublished/empty pages.
        """
        from fastapi import HTTPException
        from fastapi.responses import RedirectResponse

        self._current_request = request
        self._draft_settings = None
        self._preview_theme_module_id = None
        self._preview_mode = False

        # Check for preview mode (allows viewing unpublished pages)
        preview = request.query_params.get("preview")
        if preview:
            self._preview_mode = True

        # Check for draft data in preview mode
        # Method 1: Token-based (POST draft to API, use token in URL) - preferred
        preview_token = request.query_params.get("preview_token")
        if preview and preview_token:
            try:
                # Fetch draft settings from cache using token
                Website = get_model("Website")
                self._draft_settings = await Website.get_preview_draft(preview_token)
            except Exception:
                # Invalid token or cache miss, ignore silently
                pass

        # Method 2: Base64 in URL (fallback for backwards compatibility)
        if not self._draft_settings:
            draft = request.query_params.get("draft")
            if preview and draft:
                try:
                    # Decode base64 JSON draft settings
                    draft_json = base64.b64decode(draft).decode("utf-8")
                    self._draft_settings = json.loads(draft_json)
                except Exception:
                    # Invalid draft data, ignore silently
                    pass

        # Check for theme preview mode
        # Usage: /?preview_theme=website_obsidian_theme
        self._preview_theme_module_id = request.query_params.get("preview_theme")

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

            # In preview mode with no sections, add a placeholder to guide user
            if not rendered_blocks:
                placeholder_html = """
                <section style="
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

    async def _get_website_for_request(self, request: Request):
        """
        Determine which website to use based on request.

        Priority:
        1. ?website=identifier query param (for dev/preview)
        2. Match Host header to Website.domain field
        3. Fall back to default website (is_default=True)
        4. Fall back to first active website

        Returns:
            Website object or None if no websites exist
        """
        from fullfinity.engine.models import elevate

        with elevate():
            env = env_ctx.get()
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

            # 2. Try to match Host header to domain field
            host = request.headers.get("host", "")
            # Remove port number if present (e.g., "localhost:8000" -> "localhost")
            host = host.split(":")[0].lower()

            if host:
                # Match exact domain or domain field
                website = await Website.filter(domain__eq=host, active__eq=True).first()
                if website:
                    return website

            # 3. Fall back to default website
            website = await Website.filter(is_default__eq=True, active__eq=True).first()
            if website:
                return website

            # 4. Fall back to first active website
            website = await Website.filter(active__eq=True).first()
            return website

    async def root(self, request: Request):
        """
        Serve the homepage based on domain routing.
        Falls back to /app redirect if no website or homepage is configured.
        """
        from fastapi.responses import RedirectResponse

        self._current_request = request

        # Get website based on domain routing
        website = await self._get_website_for_request(request)

        if website:
            # First try the explicit homepage field
            if website.homepage:
                await website.fetch_related("homepage")
                if website.homepage:
                    return await self.render_page(request, website.homepage.slug or "")

            # Fall back to finding the homepage (empty slug) for this website
            homepage = (
                await get_model("WebPage").filter(website__id__eq=website.id, slug__eq="", published__eq=True).first()
            )

            if homepage:
                return await self.render_page(request, homepage.slug or "")

        # No website or homepage configured - fall back to /app
        return RedirectResponse(url="/app")

    async def _get_page(self, path: str):
        """
        Fetch page with multi-website routing.

        For system pages (is_system=True), returns the page without website filtering.
        For regular pages, filters by the website determined from the request.
        """
        env = env_ctx.get()
        WebPage = get_model("WebPage")

        # Website admins can view unpublished pages (like preview mode)
        user_groups = list(env.user_data.get("group_names", []))
        skip_published_filter = self._preview_mode or "website_admin" in user_groups

        # First check for system pages (login, etc.) - no website filtering
        page = await WebPage.filter(slug=path, is_system__eq=True).first()

        if page:
            # System pages don't have website/theme, return as-is
            return page

        # For non-system pages, get website from request routing
        website = None
        if self._current_request:
            website = await self._get_website_for_request(self._current_request)

        if website:
            # Filter pages by this website
            if skip_published_filter:
                page = await WebPage.filter(slug=path, website__id__eq=website.id).first()
            else:
                page = await WebPage.filter(slug=path, website__id__eq=website.id, published__eq=True).first()
        else:
            # No website found, try to find any page with this slug
            if skip_published_filter:
                page = await WebPage.filter(slug=path).first()
            else:
                page = await WebPage.filter(slug=path, published__eq=True).first()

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

        entries = (
            await get_model("WebPageLayout").filter(page=page).prefetch_related("block").order_by("order ASC").all()
        )

        # Filter out deleted sections (marked for deletion but not yet saved)
        if deleted_ids:
            entries = [e for e in entries if e.id not in deleted_ids]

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
                    position=section_data.get("position", "main"),
                )
                entries.append(draft_entry)

            # Re-sort by order to interleave draft sections correctly
            entries = sorted(entries, key=lambda e: e.order or 0)

        return entries

    async def _build_render_context(self, page, layout_entries, request_context):
        """Add theme assets, SEO meta, and variables to render context."""
        context = await super()._build_render_context(page, layout_entries, request_context)

        # Get language settings with multiple sources
        env = env_ctx.get()
        date_format = "MM/DD/YYYY"
        language_id = None
        current_language_code = "en"
        current_language_direction = "ltr"

        # Fetch all active languages for the selector
        Language = get_model("Language")
        with elevate():
            active_languages = await Language.filter(active=True).order_by("name ASC").all()

        # Build languages list for template
        languages_list = [
            {"code": lang.code, "name": lang.name, "direction": lang.direction or "ltr"} for lang in active_languages
        ]
        context["_languages"] = languages_list if len(languages_list) > 1 else []

        # Determine language: 1) Cookie (explicit selection), 2) User setting, 3) Default (en)
        selected_language = None

        if self._current_request:
            # An explicit ?lang= query param wins (this is the crawlable per-language
            # URL the hreflang alternates point at); otherwise use the cookie set by
            # the on-site LanguageSelector.
            lang_param = self._current_request.query_params.get("lang")
            lang_choice = lang_param or self._current_request.cookies.get("website_language")
            if lang_choice:
                with elevate():
                    selected_language = await Language.filter(code=lang_choice, active=True).first()

        if not selected_language and env.user:
            # Fall back to user's profile language
            try:
                user = await get_model("User").filter(id=env.user.id).prefetch_related("language").first()
                if user and user.language:
                    selected_language = user.language
            except Exception:
                pass

        if selected_language:
            date_format = selected_language.date_format or "MM/DD/YYYY"
            language_id = selected_language.id
            current_language_code = selected_language.code
            current_language_direction = selected_language.direction or "ltr"

        context["date_format"] = date_format
        context["_language"] = current_language_code
        context["_language_direction"] = current_language_direction

        # Load translations and add t() function
        translations = await load_translations_for_language(env, language_id)
        context["t"] = create_translate_function(translations)
        context["_translations"] = translations  # For auto_translate

        # Add SEO fields if present on page
        if page and page.meta_title:
            context["meta_title"] = page.meta_title
        if page and page.meta_description:
            context["meta_description"] = page.meta_description
        if page and page.og_image:
            context["og_image"] = page.og_image
        if page and page.meta_keywords:
            context["meta_keywords"] = page.meta_keywords
        if page and page.canonical_url:
            context["canonical_url"] = page.canonical_url
        if page and page.seo_noindex:
            context["seo_noindex"] = True

        # Add current datetime for templates (e.g., copyright year)
        context["now"] = datetime.now()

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
        website_obj = None

        if page and page.website:
            # Page has explicit website - use it
            if isinstance(page.website, int):
                website_id = page.website
                website_obj = await get_model("Website").filter(id__eq=website_id).first()
                if website_obj:
                    website_name = website_obj.name
                    website_logo = get_attachment_url(website_obj.logo)
            else:
                website_obj = page.website
                website_id = page.website.id
                website_name = page.website.name
                website_logo = get_attachment_url(page.website.logo)
        elif self._current_request:
            # No website on page (system pages) - resolve from request
            website_obj = await self._get_website_for_request(self._current_request)
            if website_obj:
                website_id = website_obj.id
                website_name = website_obj.name
                website_logo = get_attachment_url(website_obj.logo)

        # Analytics: inject the site's Google Analytics (GA4) id when configured.
        context["google_analytics_id"] = website_obj.google_analytics_id if website_obj else None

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
            await self._apply_preview_theme(context, self._preview_theme_module_id)
        elif website_obj:
            # Normal mode - get theme from resolved website
            theme = None
            theme_module_id = None
            theme_base = None

            # Fetch theme and theme_module from website
            with elevate():
                await website_obj.fetch_related("theme")
                if website_obj.theme:
                    theme = website_obj.theme
                    await theme.fetch_related("theme_module")
                    if theme.theme_module:
                        theme_module_id = theme.theme_module.id
                        theme_base = f"/{theme.theme_module.identifier}/static"

            # Store theme_module_id for _render_block to use for template lookups
            context["_theme_module_id"] = theme_module_id

            # Set theme_base fallback if no theme_module
            if theme and not theme_base:
                theme_base = f"/website/static/themes/{theme.identifier}"

            # Load theme assets if we have a theme
            if theme:
                # Handle both full URLs (CDN) and relative paths
                def resolve_asset_path(path):
                    if path.startswith("http://") or path.startswith("https://") or path.startswith("//"):
                        return path
                    return f"{theme_base}/{path}"

                context["theme_css"] = [resolve_asset_path(f) for f in (theme.css_files or [])]
                context["theme_js"] = [resolve_asset_path(f) for f in (theme.js_files or [])]

                # Build theme variables, applying draft settings if in preview mode
                theme_variables = {
                    **(theme.css_variables or {}),
                    **(theme.settings_data or {}),
                }

                # Apply draft theme settings (key "_theme" in draft_settings)
                if self._draft_settings and "_theme" in self._draft_settings:
                    theme_variables.update(self._draft_settings["_theme"])

                context["theme_variables"] = theme_variables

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
                        "parent_id": item.parent,  # FK is stored as int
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
            context["website_name"] = website_name
            context["website_logo"] = website_logo
            context["_website_id"] = website_id  # For blog/section scoping

            # Render global footer template if website has one configured
            if website_obj:
                await website_obj.fetch_related("footer_template")
                if website_obj.footer_template:
                    footer_html = await self._render_footer_template(
                        website_obj.footer_template, context, website=website_obj
                    )
                    context["footer_html"] = footer_html

        # Add user authentication info for navbar
        user_data = env.user_data
        group_names = list(user_data.get("group_names", []))
        is_authenticated = "core_internal" in group_names or "core_portal" in group_names

        # Fallback: if user_data is empty but env.user exists, check groups via ORM
        if not is_authenticated and env.user:
            try:
                with elevate():
                    await env.user.fetch_related("groups")
                    group_names = [g.identifier for g in (env.user.groups or [])]
                    is_authenticated = "core_internal" in group_names or "core_portal" in group_names
            except Exception:
                pass

        context["is_authenticated"] = is_authenticated
        if is_authenticated:
            context["user_display_name"] = user_data.get("name", "") or (env.user.name if env.user else "")

        # Check if user is an internal user (for admin toolbar)
        is_internal_user = "core_internal" in group_names
        context["is_internal_user"] = is_internal_user

        # Build toolbar data for internal users (admin toolbar on public website)
        if is_internal_user:
            toolbar_data = {
                "websiteId": context.get("_website_id"),
                "userGroups": group_names,
                "pageType": "page",
                "pageId": page.id if page else None,
                "published": bool(page.published),
                "editUrl": f"/app/website/page-builder/{page.id}" if page else None,
                "metaTitle": context.get("meta_title") or "",
                "metaDescription": context.get("meta_description") or "",
                "hasMultipleLanguages": len(context.get("_languages", [])) > 0,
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
            return f"{theme_base}/{path}"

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

    async def _render_mega_menu_section(self, section_template, user_settings: dict, render_context: dict) -> str:
        """
        Render a section template for use as mega menu content.

        This allows menu items to use the full power of section templates
        for their dropdown content - enabling rich mega menus with any
        layout the section system supports.
        """
        template_content = section_template.template
        default_settings = section_template.default_settings or {}

        # Merge settings: defaults < user settings
        settings = {**default_settings, **user_settings}

        try:
            template = _get_compiled_template(template_content)
            html = template.render(settings=settings, section_id=f"mega-menu-{section_template.id}", **render_context)
            # Auto-translate rendered content
            return auto_translate(html, render_context.get("_translations", {}))
        except Exception as e:
            # Log error but don't break the page
            return f'<div class="text-danger p-3">Error rendering mega menu: {e}</div>'

    async def _render_footer_template(self, footer_template, render_context: dict, website=None) -> str:
        """
        Render the global footer template for the website.

        This renders the website's footer_template with theme overrides,
        used for all pages including system pages (login, etc.).

        Social links from the website model are merged into settings,
        allowing website-level social links to override template defaults.

        In preview mode, draft footer settings from _draft_settings["_footer"]
        take precedence over saved website.footer_settings.
        """
        template_identifier = footer_template.identifier
        env = env_ctx.get()
        WebsiteSectionTemplate = get_model("WebsiteSectionTemplate")

        # Get theme's module ID from render context
        theme_module_id = render_context.get("_theme_module_id")

        # Look up template - theme override first, then base
        template_record = None
        if theme_module_id:
            with elevate():
                template_record = await WebsiteSectionTemplate.filter(
                    identifier__eq=template_identifier,
                    source_module__id__eq=theme_module_id,
                ).first()

        if not template_record:
            with elevate():
                template_record = await WebsiteSectionTemplate.filter(
                    identifier__eq=template_identifier,
                ).first()

        if not template_record:
            return ""

        template_content = template_record.template
        default_settings = dict(template_record.default_settings or {})

        # Merge website footer_settings into template defaults
        # Website footer_settings override template defaults
        if website and website.footer_settings:
            default_settings.update(website.footer_settings)

        # Apply draft footer settings (preview mode)
        # Draft settings from _draft_settings["_footer"] take highest precedence
        if self._draft_settings and "_footer" in self._draft_settings:
            default_settings.update(self._draft_settings["_footer"])

        # Merge website social_links into settings
        # Website values override template defaults (and footer_settings)
        if website and website.social_links:
            social_links = website.social_links
            if social_links.get("facebook"):
                default_settings["social_facebook"] = social_links["facebook"]
            if social_links.get("twitter"):
                default_settings["social_twitter"] = social_links["twitter"]
            if social_links.get("linkedin"):
                default_settings["social_linkedin"] = social_links["linkedin"]
            if social_links.get("instagram"):
                default_settings["social_instagram"] = social_links["instagram"]
            if social_links.get("youtube"):
                default_settings["social_youtube"] = social_links["youtube"]
            if social_links.get("tiktok"):
                default_settings["social_tiktok"] = social_links["tiktok"]
            if social_links.get("github"):
                default_settings["social_github"] = social_links["github"]
            # Enable social display if any link is set
            if any(social_links.values()):
                default_settings["show_social"] = True

        try:
            template = _get_compiled_template(template_content)
            html = template.render(settings=default_settings, section_id="global-footer", **render_context)
            # Auto-translate rendered content
            return auto_translate(html, render_context.get("_translations", {}))
        except Exception as e:
            return f'<div class="text-danger p-3">Error rendering footer: {e}</div>'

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

        # Get settings from the page section (user's customized content)
        user_settings = layout_entry.settings_data if layout_entry and layout_entry.settings_data else {}

        # Get default settings from template (for any missing values)
        default_settings = template_record.default_settings or {}

        # Check for draft settings for this layout entry (real-time preview)
        draft_settings = {}
        if self._draft_settings and layout_entry.id:
            # Draft settings are keyed by layout_entry.id (as string from JSON)
            draft_key = str(layout_entry.id)
            if draft_key in self._draft_settings:
                draft_settings = self._draft_settings[draft_key]

        # Merge settings: defaults < user settings < draft settings (preview)
        settings = {
            **default_settings,
            **user_settings,
            **draft_settings,
        }

        try:
            template = _get_compiled_template(template_content)
            # Pass section_id for forms and other components that need unique IDs
            section_html = template.render(settings=settings, section_id=layout_entry.id, **render_context)
            # Auto-translate rendered content
            section_html = auto_translate(section_html, render_context.get("_translations", {}))
            # Wrap in a div with data-section-id for live preview updates
            return f'<div data-section-id="{layout_entry.id}">{section_html}</div>'
        except Exception as e:
            from fastapi import HTTPException

            section_name = layout_entry.name or "unknown"
            raise HTTPException(
                status_code=500,
                detail=f"Error rendering section '{section_name}' (template: {template_identifier}): {e}",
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

            template = _get_compiled_template(base_template_content)
            html_output = template.render(
                rendered_blocks=rendered_blocks,
                page=page,
                title=render_context.get("title", page.name),
                theme_css=render_context.get("theme_css", []),
                theme_js=render_context.get("theme_js", []),
                page_js=render_context.get("page_js", []),
                module_js=render_context.get("module_js", []),
                meta_title=render_context.get("meta_title"),
                meta_description=render_context.get("meta_description"),
                og_image=render_context.get("og_image"),
                meta_keywords=render_context.get("meta_keywords"),
                canonical_url=render_context.get("canonical_url"),
                seo_noindex=render_context.get("seo_noindex", False),
                theme_variables=render_context.get("theme_variables", {}),
                nav_items=render_context.get("nav_items", []),
                website_name=render_context.get("website_name"),
                website_logo=render_context.get("website_logo"),
                company_logo=render_context.get("company_logo"),
                footer_html=render_context.get("footer_html"),
                is_authenticated=render_context.get("is_authenticated", False),
                user_display_name=render_context.get("user_display_name", ""),
                supports_dark_mode=render_context.get("supports_dark_mode", False),
                now=render_context.get("now"),
                _language=render_context.get("_language", "en"),
                _language_direction=render_context.get("_language_direction", "ltr"),
                _languages=render_context.get("_languages", []),
                _website_id=render_context.get("_website_id"),
            )

            # Inject admin toolbar data for internal users (auto-mounted Preact component)
            toolbar_data = render_context.get("toolbar_data")
            if toolbar_data:
                toolbar_script = f"<script>window.__ffToolbarData={json.dumps(toolbar_data)}</script>"
                html_output = html_output.replace("</body>", f"{toolbar_script}\n</body>")

            return html_output
        except Exception as e:
            from fastapi import HTTPException

            raise HTTPException(status_code=500, detail=f"Error rendering page '{page.slug}': {e}")

    # -------------------------------------------------------------------------
    # Mock Page Helper
    # -------------------------------------------------------------------------

    def _create_mock_page(self, website, name: str, meta_title: str = None, meta_description: str = None):
        """
        Create a mock page object for dynamic routes (shop, blog, etc.).

        This allows dynamic pages to use the website's rendering infrastructure
        (navbar, footer, theme) without needing an actual WebPage record.
        """

        class MockPage:
            def __init__(self, website, name, meta_title, meta_description):
                self.website = website
                self.name = name
                self.meta_title = meta_title
                self.meta_description = meta_description
                self.og_image = None
                self.slug = ""

        return MockPage(website, name, meta_title, meta_description)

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

        theme_name = theme_data.get("name", theme_module_id)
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
            env = Environment()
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
                now=datetime.now(),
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
            return f'<div class="showcase-error">Error rendering {tpl["identifier"]}: {e}</div>'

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
        js_links = "\n".join(f'<script type="module" src="/{theme_module_id}/static/{f}"></script>' for f in js_files)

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
    <script type="module" src="/core/static/src/js/framework.js"></script>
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
        import os
        from fastapi.responses import FileResponse
        from fullfinity.engine.config import get_config

        default_favicon = os.path.join("static", "img", "favicon.png")

        try:
            website = await self._get_website_for_request(request)

            if website and website.favicon:
                env = env_ctx.get()
                Attachment = get_model("Attachment")
                attachment = await Attachment.filter(id=website.favicon).first()

                if attachment and attachment.filepath:
                    filepath = attachment.filepath
                    if not os.path.isabs(filepath):
                        filepath = os.path.join(get_config("FILESTORE_PATH"), filepath)

                    if os.path.exists(filepath):
                        return FileResponse(filepath, media_type=attachment.mimetype or "image/x-icon")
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
            scheme = request.url.scheme or "https"
            return f"{scheme}://{host}"

        return (get_config("BASE_URL", "") or "").rstrip("/")

    async def _check_redirect(self, request: Request, path: str):
        """Return a RedirectResponse if an active WebsiteRedirect matches `path`.

        Matches with/without a leading slash; a website-scoped redirect wins for
        its site, otherwise a global (no-website) redirect applies.
        """
        from fastapi.responses import RedirectResponse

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
        return RedirectResponse(url=dest, status_code=status)

    @route("/robots.txt", methods=["GET"], auth="public")
    async def robots_txt(self, request: Request):
        """Allow crawling of public pages, keep crawlers out of the app/API
        surfaces, and point them at the sitemap."""
        from fastapi.responses import Response

        website = await self._get_website_for_request(request)
        base = self._site_base_url(request, website)

        lines = [
            "User-agent: *",
            "Disallow: /app",
            "Disallow: /api",
            "Disallow: /auth",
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
            # CMS pages — published and not flagged noindex.
            WebPage = get_model("WebPage")
            page_filter = {"published__eq": True, "seo_noindex__eq": False}
            if website:
                page_filter["website__eq"] = website.id
            for page in await WebPage.filter(**page_filter).all():
                slug = (page.slug or "").strip("/")
                loc = f"{base}/{slug}" if slug else f"{base}/"
                urls.append((loc, page.updated_date))

            # Blog posts — only when the blog module is installed.
            try:
                BlogPost = get_model("BlogPost")
            except Exception:
                BlogPost = None
            if BlogPost is not None:
                post_filter = {"status__eq": "Published"}
                if website:
                    post_filter["website__eq"] = website.id
                for post in await BlogPost.filter(**post_filter).all():
                    if post.slug:
                        urls.append((f"{base}/blog/{post.slug.strip('/')}", post.updated_date))

            # Shop products — only when ecommerce has extended Product.
            try:
                Product = get_model("Product")
            except Exception:
                Product = None
            if Product is not None and "website_published" in Product._fields:
                for product in await Product.filter(website_published__eq=True).all():
                    if product.website_slug:
                        urls.append((f"{base}/shop/product/{product.website_slug.strip('/')}", product.updated_date))

        parts = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
        ]
        for loc, lastmod in urls:
            parts.append("  <url>")
            parts.append(f"    <loc>{escape(loc)}</loc>")
            if lastmod:
                parts.append(f"    <lastmod>{lastmod.strftime('%Y-%m-%d')}</lastmod>")
            parts.append("  </url>")
        parts.append("</urlset>")
        return Response(content="\n".join(parts) + "\n", media_type="application/xml")
