# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Public help center — rendered inside the website chrome (nav + theme + footer).

Routes
------
- /help                         — home: hero search + collection cards + popular.
- /help/category/<slug>         — one collection: its published articles.
- /help/article/<slug>          — a single article + "was this helpful?" + related.
- /help/search?q=               — full-page search results.
- /help/suggest?q=              — public JSON for the instant-search dropdown.
- /help/search.json?q=          — public JSON search for clients elsewhere: the in-app Help
                                  panel and the assistant (which asks for article text too).
- /help/article/<id>/helpful    — public "was this helpful?" vote (JSON).
- /api/help/suggest             — internal article suggestions (agent-side deflection).

This controller inherits the website's `web` controller (``__inherit__ = "web"``) so
every page reuses `_build_render_context`/`_render_page`/`_build_response` — the same
navbar, theme variables and footer every other website page gets. Help content is
rendered from Jinja templates in this module's ``templates/`` dir and dropped into the
site's ``<main>`` as a single block, exactly like the blog module does it.

Reads run under elevate() so anonymous visitors can see published articles and vote
without an account (votes only ever increment a counter — nothing sensitive is exposed; each
vote costs a proof of work and counts once per client address per article per day).
Category URLs are slugified from the category name on the fly (a handful of collections;
no need for a stored slug column), while articles carry their own stable ``slug``.
"""

import os

from fastapi import Request, HTTPException
from fastapi.responses import JSONResponse
from jinja2 import Environment, FileSystemLoader
from typing import Dict, Any

from fullfinity.engine.altcha import verify_solution
from fullfinity.engine.base import elevate, get_model, Q, t
from fullfinity.engine.context import env_ctx
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.env import Env
from fullfinity.engine.jinja_filters import install_translation_global, template_bytecode_cache
from fullfinity.engine.module_registry import get_installed_modules
from fullfinity.engine.base import client_ip


# One client address's vote on one article counts once per this window.
_VOTE_WINDOW_SECONDS = 24 * 3600

# Help-center content templates (content only — the website base template supplies the
# navbar, footer and theme around whatever these render).
_template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates")
help_jinja_env = install_translation_global(
    Environment(
        loader=FileSystemLoader(_template_dir),
        bytecode_cache=template_bytecode_cache(),
        autoescape=True,
    )
)


class KnowledgeController(Controller):
    __inherit__ = "web"

    # ------------------------------------------------------------------ helpers

    async def collect_content_sitemap_urls(self, website, base):
        """Contribute the help center + published article URLs to the sitemap.

        Help articles are site-wide (not per-website), so they're included for any
        site — matching how the help center serves standalone.

        Guard on the model being present: a controller can be composed into the
        `web` MRO on a DB where its own module isn't installed."""
        urls = await super().collect_content_sitemap_urls(website, base)
        env = env_ctx.get()
        if "KbArticle" not in Env._model_caches.get(env.db_name, {}):
            return urls
        published = await get_model("KbArticle").filter(is_published__eq=True).all()
        if published:
            urls.append((f"{base}/help", None))
        for art in published:
            if art.slug:
                urls.append((f"{base}/help/article/{art.slug.strip('/')}", art.updated_date))
        return urls

    async def _resolve_company_scope(self):
        """Resolve (website, company_id) that scopes article visibility, WITHOUT
        requiring the website module. Under elevate() — a public/guest request can't
        read Website/Company: the default website's company when the website module
        is installed, else the primary company (its own + company-less articles). The
        help center works standalone; the website only enriches the chrome when present."""
        with elevate():
            try:
                Website = get_model("Website")
                website = await Website.filter(is_default=True).first()
            except Exception:
                website = None
            if website:
                await website.fetch_related("company")
                return website, (website.company.id if website.company else None)
            main = await get_model("Company").filter().order_by("id ASC").first()
            return None, (main.id if main else None)

    async def _help_shell(self, request: Request, path: str, name: str, meta_desc: str, section=None):
        """Resolve the website and build the themed render context for a help page.

        Returns (mock_page, request_context, render_context, company_id) — company_id is
        the website's owning company, used to scope which articles are visible. Returns
        (Response, None, None, None) if the multi-database selector intercepts first.
        """
        self._current_request = request
        self._preview_mode = False
        self._draft_settings = None
        self._preview_theme_module_id = None

        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result, None, None, None

        website, company_id = await self._resolve_company_scope()

        # Page stand-in. One definition of the page-like contract lives on core's `web`
        # controller, so this is identical with or without the website module installed —
        # the richer SEO/builder attributes it carries are simply unread when core alone
        # renders the page.
        mock_page = self._create_dynamic_page(
            name, website=website, section=section, meta_description=meta_desc
        )

        request_context = await self._get_request_context(request, path)
        render_context = await self._build_render_context(mock_page, [], request_context)
        # Own the description on the render context directly, so it is identical with or
        # without the website module — core's render context doesn't read page meta attrs,
        # website's does. (Article pages override it.) The title is the renderer's.
        render_context["meta_description"] = meta_desc
        return mock_page, request_context, render_context, company_id

    def _scoped(self, base_q, company_id):
        """AND the company-visibility filter onto a query: the website's own company
        plus company-less (shared) articles."""
        if company_id is None:
            return base_q
        return base_q & (Q(company=company_id) | Q(company__isnull=True))

    async def _render(self, request, template_name, mock_page, request_context, render_context, **extra):
        render_context.update(extra)
        content = help_jinja_env.get_template(template_name).render(**render_context)
        html_content = await self._render_page(mock_page, [content], render_context)
        return await self._build_response(request, html_content, request_context)

    def _category_url(self, cat) -> str:
        return f"/help/category/{cat.url_slug()}"

    async def _collections(self, company_id):
        """Published categories that have at least one published article visible to this
        company, each with its article list and count — the home page's collection cards."""
        KbCategory = get_model("KbCategory")
        KbArticle = get_model("KbArticle")
        # One query for every visible article, grouped here — not one query per category, which
        # was most of the home page's database time with the help center's seventy categories.
        by_category = {}
        for art in (
            await KbArticle.filter(self._scoped(Q(is_published=True, category__isnull=False), company_id))
            .order_by("sequence ASC", "title ASC")
            .all()
        ):
            by_category.setdefault(art.category_id, []).append(art)
        collections = []
        for cat in await KbCategory.filter().order_by("sequence ASC", "name ASC").all():
            arts = by_category.get(cat.id)
            if not arts:
                continue
            collections.append(
                {
                    "id": cat.id,
                    "name": cat.name,
                    "description": cat.description or "",
                    "icon": cat.icon or "bi-folder",
                    "url": self._category_url(cat),
                    "count": len(arts),
                    "articles": arts,
                }
            )
        return collections

    # -------------------------------------------------------------------- pages

    async def help_center_url(self) -> str | None:
        """The help center this module publishes, for surfaces with a help button."""
        return "/help"

    @route("/help", methods=["GET"], auth="public")
    async def home(self, request: Request):
        mock_page, request_context, render_context, company_id = await self._help_shell(
            request, "help", t("Help Center"), "Search articles and find answers fast."
        )
        if request_context is None:
            return mock_page  # database-selection response

        with elevate():
            collections = await self._collections(company_id)
            popular = (
                await get_model("KbArticle")
                .filter(self._scoped(Q(is_published=True), company_id))
                .order_by("view_count DESC", "title ASC")
                .limit(6)
                .all()
            )
            popular = [
                {"title": a.title, "summary": a.summary or "", "url": f"/help/article/{a.slug}"}
                for a in popular
            ]
            return await self._render(
                request,
                "help_home.jinja",
                mock_page,
                request_context,
                render_context,
                collections=collections,
                popular=popular,
                site_name=render_context.get("website_name") or "Help Center",
            )

    @route("/help/category/{slug}", methods=["GET"], auth="public")
    async def category(self, request: Request, slug: str):
        mock_page, request_context, render_context, company_id = await self._help_shell(
            request, f"help/category/{slug}", slug, "Help articles by topic.", section=t("Help Center")
        )
        if request_context is None:
            return mock_page

        with elevate():
            KbCategory = get_model("KbCategory")
            target = None
            for cat in await KbCategory.filter().order_by("sequence ASC", "name ASC").all():
                if cat.url_slug() == slug:
                    target = cat
                    break
            if not target:
                raise HTTPException(status_code=404, detail="Collection not found.")

            mock_page.name = target.name
            render_context["meta_description"] = target.description or f"Help articles about {target.name}."

            articles = (
                await get_model("KbArticle")
                .filter(self._scoped(Q(category=target.id, is_published=True), company_id))
                .order_by("sequence ASC", "title ASC")
                .all()
            )
            return await self._render(
                request,
                "help_category.jinja",
                mock_page,
                request_context,
                render_context,
                category={
                    "name": target.name,
                    "description": target.description or "",
                    "icon": target.icon or "bi-folder",
                },
                articles=[
                    {"title": a.title, "summary": a.summary or "", "url": f"/help/article/{a.slug}"}
                    for a in articles
                ],
                collections=await self._collections(company_id),
            )

    @route("/help/article/{slug}", methods=["GET"], auth="public")
    async def article(self, request: Request, slug: str):
        mock_page, request_context, render_context, company_id = await self._help_shell(
            request, f"help/article/{slug}", t("Help Center"), "Help article.", section=t("Help Center")
        )
        if request_context is None:
            return mock_page

        with elevate():
            art = (
                await get_model("KbArticle")
                .filter(self._scoped(Q(slug=slug, is_published=True), company_id))
                .first()
            )
            if not art:
                raise HTTPException(status_code=404, detail="Article not found.")
            await art.fetch_related("category")
            await art.register_view()

            # Refresh page metadata now that we have the real article.
            mock_page.name = art.title
            mock_page.meta_description = art.summary or art.title
            render_context["title"] = art.title
            render_context["meta_description"] = mock_page.meta_description

            cat = art.category
            related = []
            if cat:
                related_arts = (
                    await get_model("KbArticle")
                    .filter(self._scoped(Q(category=cat.id, is_published=True, id__neq=art.id), company_id))
                    .order_by("sequence ASC", "title ASC")
                    .limit(5)
                    .all()
                )
                related = [
                    {"title": r.title, "summary": r.summary or "", "url": f"/help/article/{r.slug}"}
                    for r in related_arts
                ]

            crumb = None
            if cat:
                crumb = {"name": cat.name, "url": self._category_url(cat)}

            return await self._render(
                request,
                "help_article.jinja",
                mock_page,
                request_context,
                render_context,
                article={
                    "id": art.id,
                    "title": art.title,
                    "summary": art.summary or "",
                    "content": art.content or "",
                    "helpful_yes": art.helpful_yes,
                    "helpful_no": art.helpful_no,
                },
                category_crumb=crumb,
                related=related,
            )

    @route("/help/search", methods=["GET"], auth="public")
    async def search(self, request: Request, q: str = ""):
        mock_page, request_context, render_context, company_id = await self._help_shell(
            request, "help/search", t("Search"), "Search the help center.", section=t("Help Center")
        )
        if request_context is None:
            return mock_page

        with elevate():
            results = await get_model("KbArticle").search(q, limit=30, company_id=company_id)
            results = [
                {"title": a.title, "summary": a.summary or "", "url": f"/help/article/{a.slug}"}
                for a in results
            ]
            return await self._render(
                request,
                "help_search.jinja",
                mock_page,
                request_context,
                render_context,
                query=q,
                results=results,
            )

    # ---------------------------------------------------------------- JSON APIs

    @route("/help/suggest", methods=["GET"], auth="public")
    async def public_suggest(self, request: Request, q: str = ""):
        """Instant-search results for the help-center search box (public), scoped to the
        current website's company."""
        self._current_request = request
        _, company_id = await self._resolve_company_scope()
        with elevate():
            articles = await get_model("KbArticle").search(q, limit=6, company_id=company_id)
            return [
                {"title": a.title, "summary": a.summary or "", "url": f"/help/article/{a.slug}"}
                for a in articles
            ]

    @route("/help/search.json", methods=["GET"], auth="public")
    async def search_json(self, request: Request, q: str = "", app: str = "", text: int = 0, limit: int = 30):
        """The help center's search, for a client somewhere else — the in-app Help panel as the
        user types, and the assistant answering "how do I…". One search for both, run HERE, so
        the panel and the assistant can never offer different articles for the same words.

        `app` ranks that app's articles first (see `KbArticle.search`); `in_app` says which
        ones are. `text=1` adds each article's body as plain text with its on-screen labels
        still marked (`article_text`) and caps the result at five — that is a reader who will
        quote the article, not one choosing from a list. `release` is the version these
        articles describe (help covers the latest release only), so a client on an older one
        can say a screen may differ.

        Public and cookie-less, scoped like every other help page: the website's company plus
        shared articles.
        """
        from fullfinity import __version__

        self._current_request = request
        _, company_id = await self._resolve_company_scope()
        with_text = bool(text)
        limit = max(1, min(int(limit or 30), 5 if with_text else 30))
        with elevate():
            articles = await get_model("KbArticle").search(q, limit=limit, company_id=company_id, app=app)
            KbArticle = get_model("KbArticle")
            rows = []
            for a in articles:
                row = {
                    "title": a.title,
                    "description": a.summary or "",
                    "category": a.category.name if a.category else "",
                    "in_app": a.in_app(app),
                    "url": f"/help/article/{a.slug}",
                }
                if with_text:
                    row["text"] = KbArticle.article_text(a.content)
                rows.append(row)
        return {"release": __version__, "articles": rows}

    @route("/help/search-index.json", methods=["GET"], auth="public")
    async def search_index(self, request: Request):
        """Every published article in one list, for the in-app Help panel of releases up to
        0.13, which fetch it once and filter it themselves. Current releases ask
        `/help/search.json` instead; this stays for the installs that have not updated yet
        (and for Growth, which reads the article list from it).

        Public and cookie-less (the API's CORS policy lets any origin read it without
        credentials), and scoped like every other help page: the website's company plus
        shared articles. `app` is the category's slug, which the panel matches against the
        app the user has open to rank that app's articles first.
        """
        self._current_request = request
        _, company_id = await self._resolve_company_scope()
        with elevate():
            articles = (
                await get_model("KbArticle")
                .filter(self._scoped(Q(is_published=True), company_id))
                .prefetch_related("category")
                .order_by("sequence ASC", "title ASC")
                .all()
            )
            return [
                {
                    "title": a.title,
                    "description": a.summary or "",
                    "category": a.category.name if a.category else "",
                    "app": a.category.url_slug() if a.category else "",
                    "url": f"/help/article/{a.slug}",
                }
                for a in articles
            ]

    @route("/help/article/{article_id}/helpful", methods=["POST"], auth="public")
    async def helpful(self, request: Request, article_id: int, request_body: Dict[str, Any]):
        """Count one visitor's verdict on an article.

        Two costs keep the counters honest against a script: each vote carries a single-use
        proof of work (the same one the contact form requires), and one client address counts
        once per article per day — further votes are acknowledged and not counted, so a
        stuffer learns nothing from the response.
        """
        if not verify_solution(request_body.get("altcha") or ""):
            raise HTTPException(status_code=400, detail=t("Human verification failed. Please try again."))
        with elevate():
            art = await get_model("KbArticle").filter(id=article_id, is_published=True).first()
            if not art:
                raise HTTPException(status_code=404, detail="Article not found.")
            # The socket peer as resolved by the server's trusted-proxy handling — never a
            # forwarding header read here, which the client writes.
            client = client_ip(request)
            store = env_ctx.get().valstore("helpdesk_knowledge")
            key = f"helpful_vote:{art.id}:{client}"
            # One vote per address per article per window: only the first is counted.
            if not await store.hit(key, 1, _VOTE_WINDOW_SECONDS):
                await art.register_helpful(bool(request_body.get("helpful")))
        return JSONResponse(content={"ok": True})

    @route("/api/help/suggest", methods=["GET"], auth="internal")
    async def suggest(self, request: Request, q: str = ""):
        """Article suggestions for deflection — show relevant articles while a ticket is
        being written, so a self-serve answer beats opening a ticket. Scoped to the
        agent's current company."""
        company_id = env_ctx.get().default_company_id
        articles = await get_model("KbArticle").search(q, limit=5, company_id=company_id)
        return [
            {"id": a.id, "title": a.title, "slug": a.slug, "summary": a.summary, "url": f"/help/article/{a.slug}"}
            for a in articles
        ]
