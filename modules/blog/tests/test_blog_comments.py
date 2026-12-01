# SPDX-License-Identifier: Apache-2.0
"""
Tests for blog comments.

Visitor comments are created Pending and only surface publicly once approved.
Moderators approve or mark spam.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module blog -k test_blog_comments
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestBlogComments(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.website = await get_model("Website").filter().first()

    async def _post(self, slug):
        if not self.website:
            self.skipTest("no website fixture")
        BlogPost = get_model("BlogPost")
        return await BlogPost.create(
            title="Comment Test Post",
            slug=slug,
            website=self.website,
            status="Published",
        )

    async def test_submit_creates_pending_comment(self):
        post = await self._post("ct-pending")
        comment = await get_model("BlogComment").submit(
            blog_post=post,
            author_name="Alice",
            author_email="a@x.com",
            content="Great post!",
        )
        self.assertEqual(comment.status, "Pending")
        self.assertEqual(comment.author_name, "Alice")

    async def test_pending_hidden_until_approved(self):
        post = await self._post("ct-approve")
        BlogComment = get_model("BlogComment")
        comment = await BlogComment.submit(blog_post=post, author_name="Bob", content="Nice")

        approved = await BlogComment.filter(blog_post__id__eq=post.id, status__eq="Approved").all()
        self.assertEqual(len(approved), 0)

        await comment.action_approve()
        approved = await BlogComment.filter(blog_post__id__eq=post.id, status__eq="Approved").all()
        self.assertEqual(len(approved), 1)

    async def test_approved_comment_count(self):
        post = await self._post("ct-count")
        BlogComment = get_model("BlogComment")
        c1 = await BlogComment.submit(blog_post=post, author_name="A", content="1")
        await BlogComment.submit(blog_post=post, author_name="B", content="2")  # stays Pending
        await c1.action_approve()

        # The count is an aggregate, so re-reading the post is enough — there is no
        # compute to invoke, and needing one would mean the field arrived unresolved.
        post = await get_model("BlogPost").filter(id=post.id).first()
        self.assertEqual(post.approved_comment_count, 1)

    async def test_submit_requires_name_and_content(self):
        post = await self._post("ct-valid")
        BlogComment = get_model("BlogComment")
        with self.assertRaises(UserError):
            await BlogComment.submit(blog_post=post, author_name="", content="hi")
        with self.assertRaises(UserError):
            await BlogComment.submit(blog_post=post, author_name="X", content="   ")

    async def test_mark_spam(self):
        post = await self._post("ct-spam")
        BlogComment = get_model("BlogComment")
        comment = await BlogComment.submit(blog_post=post, author_name="Spammer", content="buy now")
        await comment.action_mark_spam()
        comment = await BlogComment.filter(id=comment.id).first()
        self.assertEqual(comment.status, "Spam")


class _FormRequest:
    def __init__(self, form):
        self._form = form
        self.query_params = {}
        self.headers = {}

    async def form(self):
        return self._form


class TestCommentNeedsHumanCheck(TestCase):
    """The public comment form costs a script a proof of work per comment.

    Every comment lands in the moderation queue; without a per-submission cost one script
    could bury a moderator under thousands of them.
    """

    async def _submit(self, post, form, altcha_ok):
        from unittest.mock import patch

        from fullfinity.modules.blog.routes import blog as blog_routes
        from fullfinity.modules.blog.routes.blog import BlogControllerWebsite

        website = self.website
        controller = BlogControllerWebsite()

        async def no_db_switch(request, path):
            return None

        async def this_website(request):
            return website

        controller._handle_database_selection = no_db_switch
        controller._get_website_for_request = this_website
        with patch.object(blog_routes, "verify_solution", lambda payload: altcha_ok, create=True):
            return await controller.blog_comment_submit(_FormRequest(form), post.slug)

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.website = await get_model("Website").filter().first()

    async def _post(self, slug):
        if not self.website:
            self.skipTest("no website fixture")
        return (await get_model("BlogPost").create(
            title="Human Check Post", slug=slug, website=self.website, status="Published",
        ))[0]

    async def test_a_comment_without_the_proof_is_not_queued(self):
        post = await self._post("ct-human-check-missing")
        await self._submit(post, {"author_name": "Bot", "content": "spam"}, altcha_ok=False)
        queued = await get_model("BlogComment").filter(blog_post=post.id).count()
        self.assertEqual(queued, 0, "a comment was queued without the human check")

    async def test_a_comment_with_the_proof_is_queued(self):
        post = await self._post("ct-human-check-ok")
        await self._submit(
            post, {"author_name": "Ana", "content": "Thanks", "altcha": "proof"}, altcha_ok=True,
        )
        queued = await get_model("BlogComment").filter(blog_post=post.id).count()
        self.assertEqual(queued, 1)
