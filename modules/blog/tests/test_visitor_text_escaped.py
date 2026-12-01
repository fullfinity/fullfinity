# SPDX-License-Identifier: Apache-2.0
"""A visitor's comment is shown as text, never run as markup — and the Blog Page's builder
preview gets real posts.

Both failures were silent. The blog's Jinja environment had no autoescaping, so a comment
containing `<script>` reached every reader of the post as a script. And the Post List
section named a `context_provider` that did not exist; the builder swallows a provider
error, so the preview just rendered with no posts.

Run: ./fullfinity-server -c config.yaml test --module blog -k test_visitor_text_escaped
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestBlogVisitorTextEscaped(TestCase):
    async def test_comment_markup_is_escaped(self):
        from fullfinity.modules.blog.routes.blog import blog_jinja_env

        html = blog_jinja_env.from_string("<p>{{ comment.content }}</p>").render(
            comment={"content": "<script>alert(1)</script>"}
        )
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    async def test_post_template_keeps_its_own_html(self):
        """The page builder's rendered body is server-built HTML and must survive escaping."""
        from fullfinity.modules.blog.routes.blog import blog_jinja_env

        source = blog_jinja_env.loader.get_source(blog_jinja_env, "blog_post.jinja")[0]
        self.assertIn("post_content | safe", source)

    async def test_preview_provider_returns_posts(self):
        from fullfinity.modules.blog.routes.blog import build_blog_list_preview_context

        website = await get_model("Website").filter().first()
        if not website:
            self.skipTest("no website fixture")
        await get_model("BlogPost").create(
            title="Preview Provider Post", slug="preview-provider-post", website=website, status="Published"
        )
        context = await build_blog_list_preview_context(website)
        self.assertIn("Preview Provider Post", [p.title for p in context["posts"]])
        self.assertIn("pagination", context)
        self.assertIn("categories", context)
