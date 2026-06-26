"""
Blog Module Tests

Tests for:
- BlogPost lifecycle (Draft → Published → Archived)
- Slug validation and auto-generation
- BlogCategory with post counts
- BlogTag creation and slug
- View count incrementing
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class BlogTestBase(TestCase):
    """Base class with shared setup for blog tests."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        User = get_model("User")
        Website = get_model("Website")

        cls.admin = await User.filter(name__eq="admin").first()
        cls.website = await Website.filter().first()


class TestBlogPostLifecycle(BlogTestBase):
    """Test blog post state transitions."""

    async def test_create_default_draft(self):
        """Test that new blog posts default to Draft."""
        BlogPost = get_model("BlogPost")
        if not self.website:
            self.skipTest("no website fixture")

        post = await BlogPost.create(
            title="Test Draft Post",
            slug="test-draft-post",
            website=self.website,
        )
        self.assertEqual(post.status, "Draft")

    async def test_publish_post(self):
        """Test Draft → Published transition."""
        BlogPost = get_model("BlogPost")
        if not self.website:
            self.skipTest("no website fixture")

        post = await BlogPost.create(
            title="Publish Test Post",
            slug="publish-test-post",
            website=self.website,
        )
        await post.action_publish()
        self.assertEqual(post.status, "Published")
        self.assertIsNotNone(post.published_date)

    async def test_unpublish_post(self):
        """Test Published → Draft transition."""
        BlogPost = get_model("BlogPost")
        if not self.website:
            self.skipTest("no website fixture")

        post = await BlogPost.create(
            title="Unpublish Test Post",
            slug="unpublish-test-post",
            website=self.website,
        )
        await post.action_publish()
        await post.action_unpublish()
        self.assertEqual(post.status, "Draft")

    async def test_archive_post(self):
        """Test archiving a post."""
        BlogPost = get_model("BlogPost")
        if not self.website:
            self.skipTest("no website fixture")

        post = await BlogPost.create(
            title="Archive Test Post",
            slug="archive-test-post",
            website=self.website,
        )
        await post.action_archive()
        self.assertEqual(post.status, "Archived")


class TestBlogPostSlug(BlogTestBase):
    """Test slug validation and auto-generation."""

    async def test_valid_slug(self):
        """Test that valid slug is accepted."""
        BlogPost = get_model("BlogPost")
        if not self.website:
            self.skipTest("no website fixture")

        post = await BlogPost.create(
            title="Valid Slug Post",
            slug="valid-slug-post",
            website=self.website,
        )
        self.assertEqual(post.slug, "valid-slug-post")

    async def test_invalid_slug_rejected(self):
        """Test that invalid slug format is rejected."""
        BlogPost = get_model("BlogPost")
        if not self.website:
            self.skipTest("no website fixture")

        with self.assertRaises((UserError, Exception)):
            await BlogPost.create(
                title="Bad Slug Post",
                slug="Bad Slug With Spaces",
                website=self.website,
            )

    async def test_slug_auto_generated_from_title(self):
        """Test that slug is auto-generated from title via UI effect."""
        BlogPost = get_model("BlogPost")
        if not self.website:
            self.skipTest("no website fixture")

        # on_title_change only generates slug when slug is empty
        post = await BlogPost.new({"title": "Auto Generated Slug"})
        post.slug = ""
        await post.on_title_change()
        self.assertIsNotNone(post.slug)
        self.assertEqual(post.slug, "auto-generated-slug")

    async def test_slug_unique(self):
        """Test that slugs must be unique."""
        BlogPost = get_model("BlogPost")
        if not self.website:
            self.skipTest("no website fixture")

        await BlogPost.create(
            title="First Slug Post",
            slug="unique-slug-test",
            website=self.website,
        )
        with self.assertRaises(Exception):
            await BlogPost.create(
                title="Second Slug Post",
                slug="unique-slug-test",
                website=self.website,
            )


class TestBlogPostViewCount(BlogTestBase):
    """Test view count incrementing."""

    async def test_increment_view_count(self):
        """Test that view count increments."""
        BlogPost = get_model("BlogPost")
        if not self.website:
            self.skipTest("no website fixture")

        post = await BlogPost.create(
            title="View Count Post",
            slug="view-count-post",
            website=self.website,
        )
        self.assertEqual(post.view_count, 0)

        await post.increment_view_count()
        self.assertEqual(post.view_count, 1)

        await post.increment_view_count()
        self.assertEqual(post.view_count, 2)


class TestBlogCategory(BlogTestBase):
    """Test blog categories."""

    async def test_create_category(self):
        """Test creating a blog category."""
        BlogCategory = get_model("BlogCategory")

        category = await BlogCategory.create(
            name="Technology",
            slug="technology",
        )
        self.assertIsNotNone(category.id)
        self.assertEqual(category.name, "Technology")

    async def test_category_slug_validation(self):
        """Test that category slug must match pattern."""
        BlogCategory = get_model("BlogCategory")

        with self.assertRaises((UserError, Exception)):
            await BlogCategory.create(
                name="Bad Category",
                slug="Bad Category Slug",
            )

    async def test_category_post_count(self):
        """Test that post_count is computed correctly."""
        BlogCategory = get_model("BlogCategory")
        BlogPost = get_model("BlogPost")
        if not self.website:
            self.skipTest("no website fixture")

        category = await BlogCategory.create(
            name="Count Category",
            slug="count-category",
        )

        post = await BlogPost.create(
            title="Category Post",
            slug="category-post-test",
            website=self.website,
            category=category,
        )
        await post.action_publish()

        await category.calculate_post_count()
        self.assertGreaterEqual(category.post_count, 1)

    async def test_category_ordering(self):
        """Test that categories are ordered by sequence then name."""
        BlogCategory = get_model("BlogCategory")

        cat1 = await BlogCategory.create(name="Zebra", slug="zebra-cat", sequence=10)
        cat2 = await BlogCategory.create(name="Alpha", slug="alpha-cat", sequence=5)

        categories = await BlogCategory.filter(slug__in=["zebra-cat", "alpha-cat"]).order_by("sequence ASC").all()

        if len(categories) >= 2:
            self.assertEqual(categories[0].slug, "alpha-cat")


class TestBlogTag(BlogTestBase):
    """Test blog tags."""

    async def test_create_tag(self):
        """Test creating a blog tag."""
        BlogTag = get_model("BlogTag")

        tag = await BlogTag.create(
            name="Python",
            slug="python",
        )
        self.assertIsNotNone(tag.id)
        self.assertEqual(tag.name, "Python")

    async def test_tag_slug_validation(self):
        """Test tag slug validation."""
        BlogTag = get_model("BlogTag")

        with self.assertRaises((UserError, Exception)):
            await BlogTag.create(
                name="Bad Tag",
                slug="Bad Tag Slug!",
            )

    async def test_tag_color_default(self):
        """Test that tag color defaults to blue."""
        BlogTag = get_model("BlogTag")

        tag = await BlogTag.create(name="Color Test", slug="color-test")
        self.assertEqual(tag.color, "blue")

    async def test_post_with_tags(self):
        """Test assigning tags to a blog post."""
        BlogPost = get_model("BlogPost")
        BlogTag = get_model("BlogTag")
        if not self.website:
            self.skipTest("no website fixture")

        tag1 = await BlogTag.create(name="Tag One", slug="tag-one-test")
        tag2 = await BlogTag.create(name="Tag Two", slug="tag-two-test")

        post = await BlogPost.create(
            title="Tagged Post",
            slug="tagged-post-test",
            website=self.website,
        )
        await post.update(tags=[["L", tag1.id], ["L", tag2.id]])
        await post.fetch_related("tags")
        self.assertEqual(len(post.tags), 2)


class TestBlogRss(BlogTestBase):
    """RSS feed building."""

    async def test_build_rss_includes_published_posts(self):
        from fullfinity.modules.blog.routes.blog import build_blog_rss

        BlogPost = get_model("BlogPost")
        if not self.website:
            self.skipTest("no website fixture")

        p1 = await BlogPost.create(
            title="First RSS Post",
            slug="first-rss-post",
            excerpt="Hello world",
            website=self.website,
            status="Published",
        )
        p2 = await BlogPost.create(
            title="Second RSS Post",
            slug="second-rss-post",
            website=self.website,
            status="Published",
        )

        xml = build_blog_rss([p1, p2], "https://blog.test", "My Site")
        self.assertIn('<rss version="2.0">', xml)
        self.assertEqual(xml.count("<item>"), 2)
        self.assertIn("<title>First RSS Post</title>", xml)
        self.assertIn("https://blog.test/blog/second-rss-post", xml)
        self.assertIn("<title>My Site</title>", xml)  # channel title

    async def test_build_rss_escapes_and_handles_empty(self):
        from fullfinity.modules.blog.routes.blog import build_blog_rss

        BlogPost = get_model("BlogPost")
        if not self.website:
            self.skipTest("no website fixture")

        post = await BlogPost.create(
            title="Tips & Tricks <b>",
            slug="tips-tricks",
            website=self.website,
            status="Published",
        )
        xml = build_blog_rss([post], "https://blog.test", "Site")
        self.assertIn("Tips &amp; Tricks &lt;b&gt;", xml)  # XML-escaped
        # No posts → still valid RSS with no items
        empty = build_blog_rss([], "https://blog.test", "Site")
        self.assertIn("<channel>", empty)
        self.assertNotIn("<item>", empty)


class TestBlogTagFilter(BlogTestBase):
    """Posts can be filtered by tag slug (backing the /blog/tag/<slug> route)."""

    async def test_filter_posts_by_tag_slug(self):
        BlogPost = get_model("BlogPost")
        BlogTag = get_model("BlogTag")
        if not self.website:
            self.skipTest("no website fixture")

        tag = await BlogTag.create(name="Release Notes", slug="release-notes")
        tagged = await BlogPost.create(
            title="Tagged Post",
            slug="tagged-post",
            website=self.website,
            status="Published",
        )
        await tagged.update(tags=[["L", tag.id]])
        await BlogPost.create(
            title="Untagged Post",
            slug="untagged-post",
            website=self.website,
            status="Published",
        )

        results = await BlogPost.filter(tags__slug__eq="release-notes", website__id__eq=self.website.id).all()
        slugs = [p.slug for p in results]
        self.assertIn("tagged-post", slugs)
        self.assertNotIn("untagged-post", slugs)
