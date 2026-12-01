# SPDX-License-Identifier: Apache-2.0
from datetime import datetime

from fullfinity.engine.base import *
from fullfinity.modules.website._seo import automatic_page_title

from ._helpers import slugify


class BlogPost(Model):
    _verbose_name = "Blog Post"
    _name_field = "title"
    _order_by = ["published_date DESC", "created_date DESC"]
    _collaborate = True
    _track = True
    # Nothing locks: the status is visibility, not a lifecycle. A published post is corrected
    # and re-edited in the page builder as a matter of course, and an archived one can be
    # published again.
    _controlled_edits = []

    # Content
    title = Char(max_length=255, required=True, index=True, description="Title", translate=True)
    slug = Char(max_length=255, unique=True, required=True, calculate="compute_slug", store=True, readonly=False, description="URL Slug")
    excerpt = Text(description="Excerpt", track=False, translate=True)
    # Note: Blog post content is managed via WebsitePageSection (sections)
    # Use the page builder to edit blog post content
    featured_image = File(description="Featured Image", public=True)

    # Website scope
    website = ManyToOne("Website", related_name="blog_posts", required=True, on_delete="CASCADE", description="Website")

    # Classification
    category = ManyToOne("BlogCategory", related_name="posts", on_delete="SET NULL", description="Category")
    tags = ManyToMany("BlogTag", through="BlogPostTag", related_name="posts", description="Tags")

    # Meta
    author = ManyToOne(
        "User",
        related_name="blog_posts",
        on_delete="SET NULL",
        description="Author",
        filter="Q(groups__identifier='core_internal')",
    )
    status = Selection(choices=["Draft", "Published", "Archived"], default="Draft", max_length=20, description="Status")
    published_date = Datetime(description="Published Date")
    view_count = Integer(default=0, readonly=True, description="Views")

    # SEO
    meta_title = Char(max_length=255, description="SEO Title", translate=True)
    meta_description = Text(description="SEO Description", translate=True)

    # Comments
    comments = OneToMany("BlogComment", related_name="blog_post", description="Comments")
    approved_comment_count = Integer(
        default=0,
        description="Approved Comments",
        aggregate=Count("comments", filter=Q(status="Approved")),
        store=False,
    )

    @Model.client_callable
    async def action_translate_content(self):
        """Translate this post's copy — its sections, title, excerpt and SEO text — with AI.
        The same implementation the page builder's Translate button runs for a web page."""
        await self.fetch_related("sections")
        return await get_model("WebPageLayout").translate_with_ai(self, self.sections or [])

    @Model.validate("slug")
    async def validate_slug(self):
        if self.slug:
            import re

            if not re.match(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", self.slug):
                raise UserError("Slug must contain only lowercase letters, numbers, and hyphens")

    @Model.calculate("title")
    async def compute_slug(self):
        """The address starts from the title; once it has one, renaming never moves it."""
        for record in self:
            record.slug = record.slug or slugify(record.title)

    async def action_publish(self):
        """Publish the blog post."""
        if self.status == "Published":
            raise UserError("Post is already published")
        self.status = "Published"
        if not self.published_date:
            self.published_date = utc_now()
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
        self.view_count = (self.view_count) + 1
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

    # === Page builder contract (see WebsiteBuilderContentType) ===

    async def _featured_image_ref(self):
        """The featured image as the `{id, url}` reference a File field speaks.

        Not a URL string. A File's URL is SIGNED and expires, so it is freshly minted on
        every read — which made it useless as a stored value and useless to compare against:
        the panel showed the reader a signed link to retype, and every Save saw a "different"
        URL and re-fetched the picture into a second attachment. The id is the identity; the
        url is for showing the picture. `File` accepts this pair back verbatim.
        """
        return (await serialize(self, ["featured_image"])).get("featured_image") or None

    @Model.client_callable
    async def builder_payload(self):
        """Everything the page builder needs to open this post."""
        await self.fetch_related("website")
        website = self.website
        return {
            "id": self.id,
            "name": self.title,
            "slug": self.slug or "",
            "website": (
                {"id": website.id, "identifier": website.identifier, "name": website.name} if website else None
            ),
            "preview_path": f"/blog/{self.slug}" if self.slug else "/blog",
            "sections_owner": {"field": "blog_post", "id": self.id},
            # Draft and Published are what the panel toggles between; a post is archived from
            # the post itself, which is where that decision belongs.
            "publish": {"kind": "switch", "value": self.status == "Published"},
            "seo": {
                "meta_title": self.meta_title or "",
                "meta_description": self.meta_description or "",
                # A post's social image IS its featured image — one picture, not two.
                "og_image": await self._featured_image_ref(),
                # A post has nowhere to store a robots directive, so the panel offers none.
                "noindex": None,
            },
            # What the page emits when the overrides are empty — shown as placeholders so an
            # empty box reads as "automatic", not "missing".
            "seo_placeholders": {
                "meta_title": automatic_page_title(self.title, website.name if website else None, is_home=False),
                "meta_description": self.excerpt or "",
            },
            "labels": {
                "name": t("Title"),
                "slug_placeholder": "my-blog-post",
                "og_image": t("Featured Image URL"),
                "og_image_hint": t("Shown on the post and when it is shared on social media."),
            },
        }

    @Model.client_callable
    async def builder_save_settings(self, values):
        """Write the builder's settings panel back onto this post."""
        vals = {
            "title": values.get("name"),
            "slug": values.get("slug") or "",
            "meta_title": values.get("meta_title") or "",
            "meta_description": values.get("meta_description") or "",
            "status": "Published" if values.get("publish") else "Draft",
        }
        # The same rule as action_publish. A post published here with no date shows none, and
        # sorts above everything else in the listing, since a descending sort puts blanks first.
        if values.get("publish") and not self.published_date:
            vals["published_date"] = utc_now()
        # The picker hands back the same `{id, url}` reference it was given, and `File`
        # resolves it to the attachment it already names — so re-saving a post it did not
        # change is a no-op rather than a fresh copy of the picture. A bare string is still
        # honoured (an external URL, or a client that predates the picker): File fetches it.
        vals["featured_image"] = get_model("WebsiteBuilderContentType").image_write_value(
            values.get("og_image")
        )
        await self.update(**vals)
        return {"ok": True}

    @Model.client_callable
    async def builder_resolve(cls, website_id, path):
        """The post at /blog/<slug>, or None. The listing page itself is a WebPage, not
        this type's, so a bare /blog is deliberately not ours."""
        parts = [p for p in (path or "").split("?")[0].split("#")[0].strip("/").split("/") if p]
        if len(parts) != 2 or parts[0] != "blog":
            return None
        post = await cls.filter(website__id__eq=website_id, slug__eq=parts[1]).first()
        return {"id": post.id} if post else None

    @Model.client_callable
    async def builder_list(cls, website_id):
        """Rows for the builder's Pages sidebar."""
        posts = await cls.filter(website__id__eq=website_id).order_by("title ASC").all()
        return [{"id": p.id, "name": p.title, "slug": p.slug or ""} for p in posts]

    @Model.client_callable
    async def builder_create(cls, website_id, name, slug, add_to_menu=False):
        """Create a draft post from the builder's sidebar."""
        post = await cls.create(title=name, slug=slug, website=website_id, status="Draft")
        post = post[0]
        return {"id": post.id, "name": post.title, "slug": post.slug or ""}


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

    # Attaching a section to a post needs no override: the base create_from_template takes
    # the owning relation by name (owner_field="blog_post"), which is exactly what this
    # module's content type declares as its section_field.
