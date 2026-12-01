# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class BlogComment(Model):
    """A visitor comment on a blog post.

    New comments are created Pending and only appear on the public post once a
    moderator approves them (or they can be marked Spam).
    """

    _verbose_name = "Blog Comment"
    _order_by = ["created_date DESC"]
    _name_field = "author_name"
    # Nothing locks: the status is a moderation flag — a moderator approves, marks spam, or
    # changes their mind, and removing a comment is part of moderating it.
    _controlled_edits = []

    blog_post = ManyToOne(
        "BlogPost",
        related_name="comments",
        required=True,
        on_delete="CASCADE",
        description="Post",
    )
    author_name = Char(max_length=120, required=True, description="Name")
    author_email = Char(max_length=255, description="Email")
    content = Text(required=True, description="Comment")
    status = Selection(
        choices=["Pending", "Approved", "Spam"],
        default="Pending",
        description="Status",
    )
    website = ManyToOne(
        "Website",
        related_name="blog_comments",
        on_delete="CASCADE",
        description="Website",
    )

    async def action_approve(self):
        await self.update(status="Approved")

    async def action_mark_spam(self):
        await self.update(status="Spam")

    async def submit(cls, blog_post, author_name, content, author_email=None):
        """Create a Pending comment for a post (used by the public submit route).
        Returns the created comment. Raises UserError on missing/blank input."""
        if not blog_post:
            raise UserError("Comment must be attached to a post.")
        if not (author_name or "").strip():
            raise UserError("Please provide your name.")
        if not (content or "").strip():
            raise UserError("Comment cannot be empty.")

        await blog_post.fetch_related("website")
        comment = await cls.create(
            blog_post=blog_post,
            author_name=author_name.strip()[:120],
            author_email=(author_email or "").strip()[:255] or None,
            content=content.strip(),
            status="Pending",
            website=blog_post.website,
        )
        return comment[0]  # create() returns a RecordList
