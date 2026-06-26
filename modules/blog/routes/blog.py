"""
BlogControllerWebsite - Extends WebController with blog routes and rendering.

Provides:
1. Public blog pages that share the website's theme and navigation
2. Pre-fetching of blog posts for blog_grid sections with source="auto"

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
from jinja2 import Environment, FileSystemLoader, FileSystemBytecodeCache

from fullfinity.engine.base import env_ctx, get_model, UserError
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.models import elevate


# Load blog content templates (content only, no navbar/footer)
_current_dir = os.path.dirname(os.path.abspath(__file__))
_template_dir = os.path.join(_current_dir, "..", "templates")
blog_jinja_env = Environment(
    loader=FileSystemLoader(_template_dir),
    bytecode_cache=FileSystemBytecodeCache(),
)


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


class BlogControllerWebsite(Controller):
    """
    Extends WebControllerWebsite with blog-specific routes and section rendering.

    Routes:
    - GET /blog - Blog listing page
    - GET /blog/category/<slug> - Posts filtered by category
    - GET /blog/<slug> - Single blog post

    Section Enhancement:
    - Pre-fetches blog posts for blog_grid sections with source="auto"
    """

    __inherit__ = "web"

    @route("/blog", methods=["GET"], auth="public")
    async def blog_list(self, request: Request):
        """Render blog listing page with all published posts."""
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
        """Public: accept a visitor comment. Created Pending for moderation, then
        redirect back to the post with a status flag."""
        db_result = await self._handle_database_selection(request, f"blog/{post_slug}")
        if db_result is not None:
            return db_result

        form = await request.form()
        outcome = "pending"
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
                outcome = "error"

        return RedirectResponse(url=f"/blog/{post_slug}?comment={outcome}#comments", status_code=303)

    @route("/blog/{post_slug}", methods=["GET"], auth="public")
    async def blog_post(self, request: Request, post_slug: str):
        """Render single blog post page."""
        return await self._render_blog_post(request, post_slug)

    async def _render_block(self, layout_entry, render_context: dict) -> str:
        """
        Override to pre-fetch blog posts for blog_grid sections with source="auto".

        When a blog_grid section has source="auto", we fetch published BlogPost
        records and inject them into settings.posts before rendering.
        """
        template_identifier = layout_entry.template_identifier

        # Check if this is a blog_grid section
        if template_identifier == "blog_grid":
            user_settings = layout_entry.settings_data if layout_entry and layout_entry.settings_data else {}

            # Check if source is "auto"
            if user_settings.get("source") == "auto":
                with elevate():
                    # Get website ID from render context for scoping
                    website_id = render_context.get("_website_id")
                    posts = await self._fetch_blog_posts_for_section(user_settings, website_id)
                    # Inject fetched posts into settings
                    user_settings = {**user_settings, "posts": posts}
                    layout_entry.settings_data = user_settings

        # Call parent's _render_block
        return await super()._render_block(layout_entry, render_context)

    async def _fetch_blog_posts_for_section(self, settings: dict, website_id: int = None) -> list:
        """
        Fetch blog posts for a blog_grid section.

        Settings:
        - limit: Number of posts to fetch (default: 3)
        - category_filter: Category slug to filter by (optional)
        - order_by: "recent" (default) or "popular"

        Args:
            settings: Section settings dict
            website_id: Website ID to scope posts to (optional)
        """
        env = env_ctx.get()
        BlogPost = get_model("BlogPost")
        BlogCategory = get_model("BlogCategory")

        limit = settings.get("limit", 3)
        category_filter = settings.get("category_filter", "")
        order_by = settings.get("order_by", "recent")

        # Build query - scope to website if provided
        query = BlogPost.filter(status__eq="Published")
        if website_id:
            query = query.filter(website__id__eq=website_id)

        # Filter by category if specified
        if category_filter:
            category = await BlogCategory.filter(slug__eq=category_filter).first()
            if category:
                query = query.filter(category__id__eq=category.id)

        # Sort
        if order_by == "popular":
            query = query.order_by("view_count DESC", "published_date DESC")
        else:
            query = query.order_by("published_date DESC")

        # Fetch posts
        posts = await query.prefetch_related("category", "author").limit(limit).all()

        # Transform to format expected by blog_grid template
        result = []
        for post in posts:
            post_data = {
                "title": post.title,
                "excerpt": post.excerpt or "",
                "link": f"/blog/{post.slug}",
                "category": post.category.name if post.category else "",
                "author": post.author.name if post.author else "",
                "date": post.published_date.strftime("%b %d, %Y") if post.published_date else "",
            }
            # Add image URL if featured_image exists
            if post.featured_image:
                post_data["image"] = f"/filestore/view/{post.featured_image}"

            result.append(post_data)

        return result

    async def _render_blog_list(self, request: Request, category_slug: str = None, tag_slug: str = None):
        """
        Render blog listing page using website's base template.

        Args:
            request: FastAPI request
            category_slug: Optional category slug to filter by
            tag_slug: Optional tag slug to filter by
        """
        self._current_request = request

        # Check for preview mode
        preview = request.query_params.get("preview")
        self._preview_mode = bool(preview)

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
            page_num = int(request.query_params.get("page", 1))
            per_page = 9

            # Build query - in preview mode, show all posts; otherwise only published
            if self._preview_mode:
                query = BlogPost.filter(website__id__eq=website.id)
            else:
                query = BlogPost.filter(status__eq="Published", website__id__eq=website.id)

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
                BlogPost.filter(status__eq="Published", website__id__eq=website.id)
                .order_by("published_date DESC")
                .limit(5)
                .all()
            )

            # Create a mock page object for render context
            if category:
                page_name = category.name
                page_meta_title = f"{category.name} - Blog"
                page_meta_desc = category.description or "Read our latest blog posts"
            elif tag:
                page_name = f"#{tag.name}"
                page_meta_title = f"{tag.name} - Blog"
                page_meta_desc = f"Posts tagged {tag.name}"
            else:
                page_name = "Blog"
                page_meta_title = "Blog"
                page_meta_desc = "Read our latest blog posts"

            mock_page = self._create_mock_page(
                website=website,
                name=page_name,
                meta_title=page_meta_title,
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

            # Render blog content template
            template = blog_jinja_env.get_template("blog_list.jinja")
            blog_content = template.render(**render_context)

            # Use website's _render_page with blog content as a rendered block
            html_content = await self._render_page(mock_page, [blog_content], render_context)

            # Build and return proper HTML response (with cookies, etc.)
            return await self._build_response(request, html_content, request_context)

    async def _render_blog_post(self, request: Request, post_slug: str):
        """
        Render single blog post page using website's base template.

        Args:
            request: FastAPI request
            post_slug: Post URL slug
        """
        self._current_request = request

        # Check for preview mode
        preview = request.query_params.get("preview")
        self._preview_mode = bool(preview)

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

            # Fetch post scoped to this website
            # In preview mode, show draft posts too
            if self._preview_mode:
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

            # Increment view count (fire and forget)
            await post.increment_view_count()

            # Fetch categories for sidebar
            categories = await BlogCategory.filter(active__eq=True).order_by("sequence ASC").all()

            # Fetch recent posts for sidebar (excluding current, scoped to website)
            recent_posts = await (
                BlogPost.filter(status__eq="Published", website__id__eq=website.id, id__neq=post.id)
                .order_by("published_date DESC")
                .limit(5)
                .all()
            )

            # Fetch related posts (same category, excluding current, scoped to website)
            related_posts = []
            if post.category:
                related_posts = await (
                    BlogPost.filter(
                        status__eq="Published",
                        website__id__eq=website.id,
                        category__id__eq=post.category,
                        id__neq=post.id,
                    )
                    .order_by("published_date DESC")
                    .limit(3)
                    .all()
                )

            # Create a mock page object for render context
            mock_page = self._create_mock_page(
                website=website,
                name=post.title,
                meta_title=post.meta_title or post.title,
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

            # Add post-specific context
            render_context.update(
                {
                    "post": post,
                    "post_content": post_content,
                    "categories": categories,
                    "recent_posts": recent_posts,
                    "related_posts": related_posts,
                    "comments": comments,
                    "comment_status": request.query_params.get("comment"),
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
                    "metaTitle": post.meta_title or "",
                    "metaDescription": post.meta_description or "",
                }

            # Render blog content template
            template = blog_jinja_env.get_template("blog_post.jinja")
            blog_content = template.render(**render_context)

            # Use website's _render_page with blog content as a rendered block
            html_content = await self._render_page(mock_page, [blog_content], render_context)

            # Build and return proper HTML response (with cookies, etc.)
            return await self._build_response(request, html_content, request_context)
