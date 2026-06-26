from fullfinity.engine.base import *
from datetime import datetime


class BlogPost(Model):
    _verbose_name = "Blog Post"
    _order_by = ["published_date DESC", "created_date DESC"]
    _collaborate = True
    _track = True

    # Content
    title = Char(max_length=255, required=True, index=True, description="Title")
    slug = Char(max_length=255, unique=True, required=True, description="URL Slug")
    excerpt = Text(description="Excerpt", track=False)
    # Note: Blog post content is managed via WebsitePageSection (sections)
    # Use the page builder to edit blog post content
    featured_image = File(description="Featured Image", public=True)

    # Website scope
    website = ManyToOne("Website", related_name="blog_posts", required=True, on_delete="CASCADE", description="Website")

    # Classification
    category = ManyToOne("BlogCategory", related_name="posts", on_delete="SET NULL", description="Category")
    tags = ManyToMany("BlogTag", through="BlogPostTag", related_name="posts", description="Tags")

    # Meta
    author = ManyToOne("User", related_name="blog_posts", on_delete="SET NULL", description="Author")
    status = Selection(choices=["Draft", "Published", "Archived"], default="Draft", max_length=20, description="Status")
    published_date = Datetime(description="Published Date")
    view_count = Integer(default=0, readonly=True, description="Views")

    # SEO
    meta_title = Char(max_length=255, description="SEO Title")
    meta_description = Text(description="SEO Description")

    # Comments
    comments = OneToMany("BlogComment", related_name="blog_post", description="Comments")
    approved_comment_count = Integer(
        default=0,
        description="Approved Comments",
        calculate="compute_approved_comment_count",
        store=False,
    )

    @Model.calculate("comments", "comments__status")
    async def compute_approved_comment_count(self):
        await self.fetch_related("comments")
        self.approved_comment_count = sum(1 for c in (self.comments or []) if c.status == "Approved")

    @Model.validate("slug")
    async def validate_slug(self):
        if self.slug:
            import re

            if not re.match(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", self.slug):
                raise UserError("Slug must contain only lowercase letters, numbers, and hyphens")

    @Model.ui_effect("title")
    async def on_title_change(self):
        if self.title and not self.slug:
            import re

            self.slug = re.sub(r"[^a-z0-9]+", "-", self.title.lower()).strip("-")

    async def action_publish(self):
        """Publish the blog post."""
        if self.status == "Published":
            raise UserError("Post is already published")
        self.status = "Published"
        if not self.published_date:
            self.published_date = datetime.now()
        await self.save()

    async def action_unpublish(self):
        """Unpublish the blog post (set to draft)."""
        if self.status != "Published":
            raise UserError("Post is not published")
        self.status = "Draft"
        await self.save()

    async def action_archive(self):
        """Archive the blog post."""
        if self.status == "Archived":
            raise UserError("Post is already archived")
        self.status = "Archived"
        await self.save()

    async def increment_view_count(self):
        """Increment view count (called from public route)."""
        self.view_count = (self.view_count or 0) + 1
        await self.save()

    async def action_open_page_builder(self):
        """Open the page builder to edit blog post content."""
        # The page builder will load this blog post and its sections
        # based on the blog_post FK on WebsitePageSection
        return {
            "type": "url",
            "url": f"/app/website/page-builder/blog/{self.id}",
            "target": "self",
        }


class BlogPostTag(Model):
    _verbose_name = "Blog Post Tag"

    post = ManyToOne("BlogPost", related_name="post_tags", on_delete="CASCADE", required=True)
    tag = ManyToOne("BlogTag", related_name="tag_posts", on_delete="CASCADE", required=True)


class WebPageLayoutBlog(Model):
    """
    Extends WebPageLayout to add blog post support.
    This allows WebsitePageSection to belong to a blog post.
    """

    __inherit__ = "WebPageLayout"

    # Optional blog post - section can belong to a page OR a blog post
    # When set, this section is part of a blog post's content instead of a page
    blog_post = ManyToOne(
        "BlogPost",
        related_name="sections",
        on_delete="CASCADE",
        description="Blog Post (if section belongs to a blog post)",
    )

    async def _resolve_website(self):
        """Extend to resolve website from blog_post."""
        website = await super()._resolve_website()
        if website:
            return website
        await self.fetch_related("blog_post")
        if self.blog_post:
            await self.blog_post.fetch_related("website")
            return self.blog_post.website
        return None

    async def create_from_template(
        cls,
        template_identifier: str,
        page_id: int = None,
        blog_post_id: int = None,
        order: int = None,
        position: str = "main",
        **kwargs,
    ):
        """Extend to support blog_post_id."""
        if blog_post_id:
            if page_id:
                raise ValueError("Cannot specify both page_id and blog_post_id")

            from fullfinity.engine.context import env_ctx

            env = env_ctx.get()

            Template = get_model("WebsiteSectionTemplate")
            template = await Template.filter(identifier=template_identifier).first()
            if not template:
                raise ValueError(f"Template '{template_identifier}' not found")

            if order is None:
                existing = await cls.filter(blog_post__id__eq=blog_post_id).count()
                order = existing + 1

            section = await cls.create(
                name=template.name,
                template_identifier=template_identifier,
                category=template.category,
                settings_data=template.default_settings or {},
                order=order,
                position=position,
                blog_post=blog_post_id,
            )
            return section

        return await super().create_from_template(
            template_identifier=template_identifier,
            page_id=page_id,
            order=order,
            position=position,
            **kwargs,
        )
