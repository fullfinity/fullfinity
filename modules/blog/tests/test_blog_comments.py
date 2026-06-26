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

        post = await get_model("BlogPost").filter(id=post.id).first()
        await post.compute_approved_comment_count()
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
