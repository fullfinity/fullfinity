# SPDX-License-Identifier: Apache-2.0
"""A blog post as a page-builder content type.

A post differs from a web page in every way the builder used to hardcode: its title field
is ``title``, its publish state is a three-value ``status``, its social image is the featured
image, and it is published under /blog/ rather than at the site root. All of that is
answered by the post itself now.

Run with:
    ./fullfinity-server -c config.yaml test --module blog -k test_blog_page_builder
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class BlogBuilderTestBase(TestCase):
    _seq = 0

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.website = await get_model("Website").filter().first()

    async def _post(self, **kw):
        BlogBuilderTestBase._seq += 1
        n = BlogBuilderTestBase._seq
        vals = {
            "title": f"Builder Post {n}",
            "slug": f"builder-post-{n}",
            "website": self.website,
        }
        vals.update(kw)
        return (await get_model("BlogPost").create([vals]))[0]


class TestBlogPostBuilderContract(BlogBuilderTestBase):
    async def test_declared_content_type(self):
        ContentType = get_model("WebsiteBuilderContentType")

        blog_type = await ContentType.filter(identifier="blog").first()
        self.assertIsNotNone(blog_type)
        self.assertEqual(blog_type.model, "BlogPost")
        self.assertEqual(blog_type.section_field, "blog_post")
        self.assertTrue(blog_type.list_in_sidebar)
        self.assertTrue(blog_type.can_create)
        # A post is not something you link into the site nav from the builder.
        self.assertFalse(blog_type.supports_menu_link)

    async def test_payload_uses_the_posts_own_vocabulary(self):
        if not self.website:
            self.skipTest("no website fixture")
        post = await self._post(title="Hello World", slug="hello-world")

        payload = await post.builder_payload()

        # The panel edits "name"; the post stores "title". That mapping lives here, not
        # in the builder.
        self.assertEqual(payload["name"], "Hello World")
        self.assertEqual(payload["preview_path"], "/blog/hello-world")
        self.assertEqual(payload["sections_owner"], {"field": "blog_post", "id": post.id})
        # A post has nowhere to keep a robots directive, so no such control is offered.
        self.assertIsNone(payload["seo"]["noindex"])

    async def test_publish_toggle_maps_onto_status(self):
        if not self.website:
            self.skipTest("no website fixture")
        post = await self._post()

        self.assertFalse((await post.builder_payload())["publish"]["value"])

        await post.builder_save_settings({"name": post.title, "slug": post.slug, "publish": True})
        post = await get_model("BlogPost").filter(id=post.id).first()
        self.assertEqual(post.status, "Published")

        await post.builder_save_settings({"name": post.title, "slug": post.slug, "publish": False})
        post = await get_model("BlogPost").filter(id=post.id).first()
        self.assertEqual(post.status, "Draft")

    async def test_publishing_from_the_builder_stamps_the_date_once(self):
        """With no date a post shows none, and a descending sort lists it above everything."""
        if not self.website:
            self.skipTest("no website fixture")
        post = await self._post()
        settings = {"name": post.title, "slug": post.slug}

        await post.builder_save_settings({**settings, "publish": False})
        post = await get_model("BlogPost").filter(id=post.id).first()
        self.assertIsNone(post.published_date)

        await post.builder_save_settings({**settings, "publish": True})
        post = await get_model("BlogPost").filter(id=post.id).first()
        first_published = post.published_date
        self.assertIsNotNone(first_published)

        await post.builder_save_settings({**settings, "publish": True})
        post = await get_model("BlogPost").filter(id=post.id).first()
        self.assertEqual(post.published_date, first_published)

    async def test_save_settings_round_trips(self):
        if not self.website:
            self.skipTest("no website fixture")
        post = await self._post()

        await post.builder_save_settings(
            {
                "name": "Renamed Post",
                "slug": "renamed-post",
                "meta_title": "Meta",
                "meta_description": "Description",
                "og_image": "",
                "publish": True,
            }
        )

        post = await get_model("BlogPost").filter(id=post.id).first()
        self.assertEqual(post.title, "Renamed Post")
        self.assertEqual(post.slug, "renamed-post")
        self.assertEqual(post.meta_title, "Meta")

    async def test_builder_list_and_create(self):
        if not self.website:
            self.skipTest("no website fixture")
        post = await self._post()

        BlogPost = get_model("BlogPost")
        rows = await BlogPost.builder_list(self.website.id)
        self.assertIn(post.id, [row["id"] for row in rows])

        created = await BlogPost.builder_create(self.website.id, "Fresh Post", "fresh-post")
        fresh = await BlogPost.filter(id=created["id"]).first()
        self.assertEqual(fresh.status, "Draft", "a post created in the builder starts as a draft")

    async def test_sections_attach_to_the_post(self):
        """No per-module override: the owning relation is passed by name."""
        if not self.website:
            self.skipTest("no website fixture")
        post = await self._post()

        Template = get_model("WebsiteSectionTemplate")
        template = await Template.filter(identifier="blog_builder_test_section").first()
        if not template:
            template = await Template.create(
                name="Blog Builder Test Section",
                identifier="blog_builder_test_section",
                template="<div>{{ settings.heading }}</div>",
                schema=[{"type": "text", "id": "heading", "label": "Heading"}],
                default_settings={"heading": "Hello"},
                category="Content",
            )

        WebsitePageSection = get_model("WebsitePageSection")
        section = await WebsitePageSection.create_from_template(
            template_identifier=template.identifier,
            owner_field="blog_post",
            owner_id=post.id,
        )

        self.assertEqual(section.blog_post_id, post.id)
        self.assertIsNone(section.page_id)
