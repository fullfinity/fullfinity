# SPDX-License-Identifier: Apache-2.0
"""
BlogControllerWebsite - Extends WebController with blog routes and rendering.

Provides:
1. Public blog pages that share the website's theme and navigation
2. The data the blog's sections draw (`build_blog_grid_context`, `build_blog_list_preview_context`)

Blog pages use the website's base template (navbar, footer, theme) and only
provide blog-specific content. This ensures consistent branding and styling
across all website pages including blog.

Note: This controller uses __inherit__ = "web" to extend the base WebController.
The WebControllerWebsite module also extends "web", so all extensions are composed
together via the controller inheritance system.
"""

import os
from fastapi import Request, HTTPException
from fastapi.responses import RedirectResponse
from jinja2 import Environment

from fullfinity.engine.altcha import verify_solution
from fullfinity.engine.base import env_ctx, get_model, UserError
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.utils import bounded_int
from fullfinity.engine.jinja_filters import install_translation_global, template_bytecode_cache
from fullfinity.engine.page_toast import redirect_with_toast
from fullfinity.engine.translation import t
from fullfinity.engine.env import Env
from fullfinity.engine.models import elevate
from fullfinity.engine.theme_templates import themeable_loader, themed_name


# Load blog content templates (content only, no navbar/footer).
#
# The loader is theme-aware: a theme that ships its own `blog_post.jinja` replaces this one, the
# way it already replaces a section by identifier. Without it a pack could restyle every section
# of a site and still not reach the page the blog renders itself, so a themed site's posts kept
# this module's markup while everything around them changed.
_current_dir = os.path.dirname(os.path.abspath(__file__))
_template_dir = os.path.join(_current_dir, "..", "templates")
blog_jinja_env = install_translation_global(
    Environment(
        loader=themeable_loader(_template_dir),
        bytecode_cache=template_bytecode_cache(),
        # Visitors write into these pages (comments, names), so everything is escaped unless
        # a template marks it safe on purpose (`|safe` on server-built HTML, `|tojson` props).
        # `select_autoescape()` would NOT cover them: it keys on .html/.xml, not .jinja.
        autoescape=True,
    )
)

# What an editor's copy of a LISTING carries. A draft is work in progress and belongs in the
# list its author is working through; "Archived" is a post its author deliberately retired, so
# putting it back in the listing would grow with every retirement and bury the live blog under
# content nobody meant to show again. Opening an archived post's own URL still works — that is
# a deliberate navigation to one address, not a list — which is why the single-post read below
# takes any status rather than this set.
LISTED_STATUSES = ["Published", "Draft"]


def build_blog_rss(posts, base_url: str, site_name: str) -> str:
    """Build an RSS 2.0 feed XML string for a list of blog posts.

    Module-level (not a controller method) so it's unit-testable without the
    runtime-composed web controller. `posts` are BlogPost records.
    """
    from xml.sax.saxutils import escape

    base = (base_url or "").rstrip("/")
    items = []
    for post in posts:
        link = f"{base}/blog/{post.slug}"
        pub = ""
        if post.published_date:
            pub = f"      <pubDate>{post.published_date.strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate>\n"
        items.append(
            "    <item>\n"
            f"      <title>{escape(post.title or '')}</title>\n"
            f"      <link>{escape(link)}</link>\n"
            f"      <guid>{escape(link)}</guid>\n"
            f"{pub}"
            f"      <description>{escape(post.excerpt or '')}</description>\n"
            "    </item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        f"    <title>{escape(site_name or 'Blog')}</title>\n"
        f"    <link>{escape(base)}/blog</link>\n"
        f"    <description>{escape(site_name or 'Blog')} blog</description>\n"
        + ("\n".join(items) + "\n" if items else "")
        + "  </channel>\n"
        "</rss>\n"
    )


async def fetch_related_posts(post, website_id: int, limit: int = 3, include_drafts: bool = False):
    """Where a reader goes next: posts in `post`'s category, else the most recent others.

    Categorising a blog is optional and plenty of blogs never do it, so "same category" cannot be
    the only answer — it used to be, and it returned nothing for an uncategorised post. The related
    section is gated on this list, so it vanished, and every post on such a blog was a dead end
    with no way out but the browser's back button. Nothing was logged, and a categorised blog
    looked fine, which is why it went unnoticed.

    So the category NARROWS the choice when there is one, and recency answers when there isn't.
    Never a mix: a handful of same-category posts is a better invitation than the same handful
    padded out with whatever else was published that month.

    `include_drafts` follows whoever is reading — see `BlogControllerWebsite._drafts_visible`.

    Module-level (not a controller method) so it's unit-testable without the
    runtime-composed web controller.
    """
    BlogPost = get_model("BlogPost")
    criteria = {
        "status__in": LISTED_STATUSES if include_drafts else ["Published"],
        "website__id__eq": website_id,
        "id__neq": post.id,
    }
    if post.category_id:
        criteria["category__id__eq"] = post.category_id
    return await (
        BlogPost.filter(**criteria)
        .order_by("published_date DESC")
        .limit(limit)
        .all()
    )


async def build_blog_list_preview_context(website):
    """The Post List section's context for the page builder's live preview.

    Named as the `blog_post_list` section template's `context_provider`. The builder calls it
    with the website and merges the result, so the section re-renders in place with the same
    keys `/blog` feeds it — first page, no category or tag. The previewer is the site's editor,
    so drafts are included and labelled exactly as they are for an editor on the live site.

    Elevated: the builder calls providers as the editing user, and a provider that raises
    leaves the preview silently empty (the caller swallows it).
    """
    per_page = 9
    with elevate():
        BlogPost = get_model("BlogPost")
        query = BlogPost.filter(status__in=LISTED_STATUSES, website__id__eq=website.id)
        total_posts = await query.count()
        total_pages = (total_posts + per_page - 1) // per_page
        posts = await (
            query.prefetch_related("category", "author")
            .order_by("published_date DESC")
            .limit(per_page)
            .all()
        )
        categories = await get_model("BlogCategory").filter(active__eq=True).order_by("sequence ASC").all()
        recent_posts = await (
            BlogPost.filter(status__in=LISTED_STATUSES, website__id__eq=website.id)
            .order_by("published_date DESC")
            .limit(5)
            .all()
        )
    return {
        "posts": posts,
        "categories": categories,
        "recent_posts": recent_posts,
        "current_category": None,
        "pagination": {
            "page": 1,
            "total_pages": total_pages,
            "total_posts": total_posts,
            "has_prev": False,
            "has_next": total_pages > 1,
            "prev_url": None,
            "next_url": "/blog?page=2" if total_pages > 1 else None,
        },
    }


#: The most a Blog Grid shows — its own Number of Posts setting's maximum.
_GRID_MAX_POSTS = 12


async def build_blog_grid_context(website, settings: dict, page_id=None) -> dict:
    """The posts a Blog Grid section shows: its site's published posts, by its settings.

    Named as the `blog_grid` section template's `data_provider`, so the live page, the builder's
    preview and a freshly added section all draw the same posts. Settings read: Number of Posts
    (`limit`), Category Filter (a category's slug — one that names no category shows no posts,
    so a typo reads as an empty grid rather than as every post on the site), and Order By
    (`recent`, or `popular` by views).

    Records, not formatted strings: the template sizes the cover with `|image` and writes the
    date with `|date` for its reader, as the blog listing does.

    Elevated: a visitor reads the grid, and published posts are public.
    """
    if website is None:
        return {"posts": []}
    limit = bounded_int(settings.get("limit"), default=3, maximum=_GRID_MAX_POSTS)
    with elevate():
        query = get_model("BlogPost").filter(status="Published", website__id__eq=website.id)
        slug = (settings.get("category_filter") or "").strip()
        if slug:
            category = await get_model("BlogCategory").filter(slug=slug).first()
            if category is None:
                return {"posts": []}
            query = query.filter(category__id__eq=category.id)
        if settings.get("order_by") == "popular":
            query = query.order_by("view_count DESC", "published_date DESC")
        else:
            query = query.order_by("published_date DESC")
        posts = await query.prefetch_related("category", "author").limit(limit).all()
    return {"posts": posts}


class BlogControllerWebsite(Controller):
    """
    Extends WebControllerWebsite with blog-specific routes and section rendering.

    Routes:
    - GET /blog - Blog listing page
    - GET /blog/category/<slug> - Posts filtered by category
    - GET /blog/<slug> - Single blog post
    """

    __inherit__ = "web"

    async def _drafts_visible(self) -> bool:
        """Does this request get to read posts the public may not?

        The same answer the rest of the site gives for an unpublished PAGE
        (`_may_see_unpublished`): whoever edits the website browses the live site and sees
        what is on it, marked as not public, rather than a blog that looks finished because
        everything unfinished is missing from it. Before this, a draft post was invisible to
        its own author unless they knew to append `?preview=1` — so the blog an editor read
        was not the blog they were working on, and an unpublished PAGE showing while a draft
        POST 404'd was the same switch answering two ways.

        Every surface that shows a draft labels it (see `post_list.jinja`, `blog_post.jinja`).
        An unlabelled one would be worse than hiding it: the editor would take the draft for
        live and the post for published.
        """
        return self._preview_mode or await self._may_see_unpublished()

    @route("/blog", methods=["GET"], auth="public")
    async def blog_list(self, request: Request):
        """Render blog listing page: published posts, plus drafts for whoever edits the site."""
        return await self._render_blog_list(request)

    # The blog index is a route-backed template page, so it is excluded from the website
    # catch-all and its sentinel slug (`__blog__`) resolves to nothing. The page builder
    # previews a page at `/<slug>`, so without this alias the canvas showed a 404 while the
    # sections panel listed the very sections that page carries.
    @route("/__blog__", methods=["GET"], auth="public")
    async def blog_page_builder_preview(self, request: Request):
        """Render the Blog Page at its builder sentinel slug (same as `/blog`)."""
        return await self._render_blog_list(request)

    @route("/blog/category/{category_slug}", methods=["GET"], auth="public")
    async def blog_category(self, request: Request, category_slug: str):
        """Render blog listing filtered by category."""
        return await self._render_blog_list(request, category_slug=category_slug)

    @route("/blog/tag/{tag_slug}", methods=["GET"], auth="public")
    async def blog_tag(self, request: Request, tag_slug: str):
        """Render blog listing filtered by tag."""
        return await self._render_blog_list(request, tag_slug=tag_slug)

    @route("/blog/rss.xml", methods=["GET"], auth="public")
    async def blog_rss(self, request: Request):
        """RSS 2.0 feed of the current website's published blog posts."""
        from fastapi.responses import Response

        with elevate():
            BlogPost = get_model("BlogPost")
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")
            posts = await (
                BlogPost.filter(status__eq="Published", website__id__eq=website.id)
                .order_by("published_date DESC")
                .limit(50)
                .all()
            )
            site_name = website.name or "Blog"

        base = self._site_base_url(request, website)
        xml = build_blog_rss(posts, base, site_name)
        return Response(content=xml, media_type="application/rss+xml")

    @route("/blog/{post_slug}/comment", methods=["POST"], auth="public")
    async def blog_comment_submit(self, request: Request, post_slug: str):
        """Public: accept a visitor comment. Created Pending for moderation, then back to the
        post, where a toast says what happened (engine/page_toast.py)."""
        db_result = await self._handle_database_selection(request, f"blog/{post_slug}")
        if db_result is not None:
            return db_result

        form = await request.form()
        # Every comment lands in the moderation queue, so a script must pay for each one: the
        # same single-use proof of work the contact form requires (attached by the page).
        if not verify_solution(form.get("altcha") or ""):
            return redirect_with_toast(
                f"/blog/{post_slug}#comments",
                t("Human verification failed. Please try again."),
                "error",
            )
        message, kind = t("Thanks! Your comment was submitted and is awaiting moderation."), "success"
        with elevate():
            BlogPost = get_model("BlogPost")
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")
            post = await BlogPost.filter(
                slug__eq=post_slug,
                status__eq="Published",
                website__id__eq=website.id,
            ).first()
            if not post:
                raise HTTPException(status_code=404, detail="Blog post not found")
            try:
                await get_model("BlogComment").submit(
                    blog_post=post,
                    author_name=form.get("author_name", ""),
                    author_email=form.get("author_email", ""),
                    content=form.get("content", ""),
                )
            except UserError:
                message = t("Sorry, your comment could not be submitted. Please provide your name and a message.")
                kind = "error"

        return redirect_with_toast(f"/blog/{post_slug}#comments", message, kind)

    @route("/blog/{post_slug}", methods=["GET"], auth="public")
    async def blog_post(self, request: Request, post_slug: str):
        """Render single blog post page."""
        return await self._render_blog_post(request, post_slug)

    async def collect_content_sitemap_urls(self, website, base):
        """Contribute published blog-post URLs to the website sitemap.

        Guard on the model being present: a controller can be composed into the
        `web` MRO on a DB where its own module isn't installed."""
        urls = await super().collect_content_sitemap_urls(website, base)
        env = env_ctx.get()
        if "BlogPost" not in Env._model_caches.get(env.db_name, {}):
            return urls
        BlogPost = get_model("BlogPost")
        post_filter = {"status__eq": "Published"}
        if website:
            post_filter["website__eq"] = website.id
        for post in await BlogPost.filter(**post_filter).all():
            if post.slug:
                urls.append((f"{base}/blog/{post.slug.strip('/')}", post.updated_date))
        return urls

    async def _render_blog_list(self, request: Request, category_slug: str = None, tag_slug: str = None):
        """
        Render blog listing page using website's base template.

        Args:
            request: FastAPI request
            category_slug: Optional category slug to filter by
            tag_slug: Optional tag slug to filter by
        """
        self._current_request = request

        # Preview state (mode + the builder's draft theme/brand/chrome) must be loaded
        # BEFORE _build_render_context below, which is what consumes it.
        await self._load_preview_state(request)

        # Handle database selection (auto-select if single db, redirect if needed)
        if category_slug:
            path = f"blog/category/{category_slug}"
        elif tag_slug:
            path = f"blog/tag/{tag_slug}"
        else:
            path = "blog"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            env = env_ctx.get()
            BlogPost = get_model("BlogPost")
            BlogCategory = get_model("BlogCategory")

            # Get website for theme/nav
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            # Get pagination params
            page_num = bounded_int(request.query_params.get("page"), default=1)
            per_page = 9

            # An editor's listing carries drafts (labelled); a visitor's carries what is live.
            drafts_visible = await self._drafts_visible()
            if self._preview_mode:
                query = BlogPost.filter(website__id__eq=website.id)
            else:
                query = BlogPost.filter(
                    status__in=LISTED_STATUSES if drafts_visible else ["Published"],
                    website__id__eq=website.id,
                )

            # Filter by category if specified
            category = None
            if category_slug:
                category = await BlogCategory.filter(slug__eq=category_slug, active__eq=True).first()
                if not category:
                    raise HTTPException(status_code=404, detail="Category not found")
                query = query.filter(category__id__eq=category.id)

            # Filter by tag if specified
            tag = None
            if tag_slug:
                BlogTag = get_model("BlogTag")
                tag = await BlogTag.filter(slug__eq=tag_slug).first()
                if not tag:
                    raise HTTPException(status_code=404, detail="Tag not found")
                query = query.filter(tags__slug__eq=tag_slug)

            # Get total count for pagination
            total_posts = await query.count()
            total_pages = (total_posts + per_page - 1) // per_page

            # Fetch posts with pagination
            posts = await (
                query.prefetch_related("category", "author")
                .order_by("published_date DESC")
                .limit(per_page)
                .offset((page_num - 1) * per_page)
                .all()
            )

            # Fetch all categories for sidebar
            categories = await BlogCategory.filter(active__eq=True).order_by("sequence ASC").all()

            # Fetch recent posts for sidebar (scoped to website)
            recent_posts = await (
                BlogPost.filter(
                    status__in=LISTED_STATUSES if drafts_visible else ["Published"],
                    website__id__eq=website.id,
                )
                .order_by("published_date DESC")
                .limit(5)
                .all()
            )

            # Create a mock page object for render context
            if category:
                page_name = category.name
                page_section = "Blog"
                page_meta_desc = category.description or "Read our latest blog posts"
            elif tag:
                page_name = f"#{tag.name}"
                page_section = "Blog"
                page_meta_desc = f"Posts tagged {tag.name}"
            else:
                page_name = "Blog"
                page_section = None
                page_meta_desc = "Read our latest blog posts"

            mock_page = self._create_dynamic_page(
                website=website,
                name=page_name,
                section=page_section,
                meta_description=page_meta_desc,
            )

            # Get request context (path already defined above for db selection)
            request_context = await self._get_request_context(request, path)

            # Build render context with theme, navbar, footer
            render_context = await self._build_render_context(mock_page, [], request_context)

            # Build listing URL helper (for pagination links)
            if category_slug:
                base_url = f"/blog/category/{category_slug}"
            elif tag_slug:
                base_url = f"/blog/tag/{tag_slug}"
            else:
                base_url = "/blog"

            # Add blog-specific context
            render_context.update(
                {
                    "posts": posts,
                    "categories": categories,
                    "recent_posts": recent_posts,
                    "current_category": category,
                    "pagination": {
                        "page": page_num,
                        "total_pages": total_pages,
                        "total_posts": total_posts,
                        "has_prev": page_num > 1,
                        "has_next": page_num < total_pages,
                        "prev_url": f"{base_url}{'?page=' + str(page_num - 1) if page_num > 2 else ''}"
                        if page_num > 1
                        else None,
                        "next_url": f"{base_url}?page={page_num + 1}" if page_num < total_pages else None,
                    },
                }
            )

            # The index's body is the editable "Blog Page": its locked post-list core (which
            # reads this render_context) plus whatever the site owner arranged around it. It
            # used to be a fixed template with no sections at all, which is why nobody could
            # put a hero above the posts or a newsletter block beneath them.
            html_content = await self._render_template_page(
                request, "blog", website, mock_page, render_context
            )
            return await self._build_response(request, html_content, request_context)

    async def _render_blog_post(self, request: Request, post_slug: str):
        """
        Render single blog post page using website's base template.

        Args:
            request: FastAPI request
            post_slug: Post URL slug
        """
        self._current_request = request

        # Preview state (mode + the builder's draft theme/brand/chrome) must be loaded
        # BEFORE _build_render_context below, which is what consumes it.
        await self._load_preview_state(request)

        # Handle database selection (auto-select if single db, redirect if needed)
        path = f"blog/{post_slug}"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            env = env_ctx.get()
            BlogPost = get_model("BlogPost")
            BlogCategory = get_model("BlogCategory")

            # Get website for theme/nav
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            # Fetch post scoped to this website. An editor asked for one address, so they get
            # what is at it whatever its status — including an archived post, which a listing
            # deliberately leaves out (see LISTED_STATUSES).
            drafts_visible = await self._drafts_visible()
            if drafts_visible:
                post = await (
                    BlogPost.filter(slug__eq=post_slug, website__id__eq=website.id)
                    .prefetch_related("category", "author", "tags")
                    .first()
                )
            else:
                post = await (
                    BlogPost.filter(slug__eq=post_slug, status__eq="Published", website__id__eq=website.id)
                    .prefetch_related("category", "author", "tags")
                    .first()
                )

            if not post:
                raise HTTPException(status_code=404, detail="Blog post not found")

            # Increment view count (fire and forget) — but a post nobody outside the site can
            # reach has no readers, so an author checking their own draft must not be counted
            # as one. The number means "people who read this", and it is shown to the author
            # as exactly that.
            if post.status == "Published":
                await post.increment_view_count()

            # Fetch categories for sidebar
            categories = await BlogCategory.filter(active__eq=True).order_by("sequence ASC").all()

            # Fetch recent posts for sidebar (excluding current, scoped to website)
            recent_posts = await (
                BlogPost.filter(
                    status__in=LISTED_STATUSES if drafts_visible else ["Published"],
                    website__id__eq=website.id,
                    id__neq=post.id,
                )
                .order_by("published_date DESC")
                .limit(5)
                .all()
            )

            # Fetch related posts (same category, excluding current, scoped to website)
            related_posts = await fetch_related_posts(post, website.id, include_drafts=drafts_visible)

            # Create a mock page object for render context
            mock_page = self._create_dynamic_page(
                website=website,
                name=post.title,
                meta_title=post.meta_title,
                meta_description=post.meta_description or post.excerpt,
            )

            # Get request context (path already defined above for db selection)
            request_context = await self._get_request_context(request, path)

            # Fetch the post's content sections (WebPageLayout records that
            # belong to this blog post) and render them to HTML. Blog post
            # content is managed via the page builder as sections, not a
            # single `content` field on BlogPost.
            post_sections = (
                await get_model("WebPageLayout")
                .filter(blog_post__id__eq=post.id)
                .prefetch_related("block")
                .order_by("order ASC")
                .all()
            )

            # Build render context with theme, navbar, footer
            render_context = await self._build_render_context(mock_page, [], request_context)

            rendered_sections = await self._render_blocks(post_sections, render_context) if post_sections else []
            post_content = "\n".join(rendered_sections)

            # Approved comments for public display (newest first by id is fine).
            comments = await (
                get_model("BlogComment")
                .filter(blog_post__id__eq=post.id, status__eq="Approved")
                .order_by("created_date ASC")
                .all()
            )

            # What THIS SITE has chosen to show around a post. Fields on the Website record,
            # not company-level config: an install can host several sites and each decides for
            # itself, exactly as it does for its theme, header and footer.
            blog_display = {
                "blog_show_sidebar": website.blog_show_sidebar,
                "blog_show_categories": website.blog_show_categories,
                "blog_show_recent_posts": website.blog_show_recent_posts,
                "blog_show_tags": website.blog_show_tags,
                "blog_show_share": website.blog_show_share,
                "blog_show_comments": website.blog_show_comments,
            }

            # Add post-specific context
            render_context.update(
                {
                    **blog_display,
                    "post": post,
                    "post_content": post_content,
                    "categories": categories,
                    "recent_posts": recent_posts,
                    "related_posts": related_posts,
                    "comments": comments,
                    "request_url": str(request.url),
                }
            )

            # Override toolbar data for blog post (page builder uses blog route)
            if render_context.get("is_internal_user"):
                render_context["toolbar_data"] = {
                    **render_context.get("toolbar_data", {}),
                    "pageType": "blog",
                    "pageId": post.id,
                    "published": post.status == "Published",
                    "editUrl": f"/app/website/page-builder/blog/{post.id}",
                    # The effective meta — what the page emits — not just the overrides:
                    # a post falls back to its title and its excerpt, so reading the two
                    # override fields alone reported "missing" on a post that has both.
                    "metaTitle": self._page_title(mock_page, render_context),
                    "metaDescription": mock_page.meta_description or "",
                }

            # Render blog content template
            template = blog_jinja_env.get_template(themed_name("blog_post.jinja"))
            blog_content = template.render(**render_context)

            # Use website's _render_page with blog content as a rendered block
            html_content = await self._render_page(mock_page, [blog_content], render_context)

            # Build and return proper HTML response (with cookies, etc.)
            return await self._build_response(request, html_content, request_context)
