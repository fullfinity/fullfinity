# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._constants import POST_STATUSES
from ._format import slugify
from ._posting import assert_may_post


class ForumTopic(Model):
    """A thread: a title and the conversation under it.

    What the topic SAYS is its opening post — a ForumPost like every reply — so votes,
    reports, moderation and editing work identically on a question and on its answers. The
    topic's own `status` is a stored mirror of that post's status, never set separately: a
    topic is visible exactly when its opening post is, and there is no second switch that
    could disagree with it.
    """

    _verbose_name = "Forum Topic"
    _name_field = "title"
    _order_by = ["pinned DESC", "last_activity_date DESC", "id DESC"]
    # Nothing locks: Open/Closed only says whether replies are taken — a closed topic is still
    # pinned, retitled, tagged and reopened by moderators, and its view counter keeps counting.
    _controlled_edits = []

    forum = ManyToOne("Forum", related_name="topics", required=True, on_delete="CASCADE", description="Forum")
    title = Char(max_length=255, required=True, index=True, description="Title")
    slug = Char(max_length=255, description="URL Slug", readonly=True)
    author = ManyToOne(
        "Contact",
        related_name="forum_topics",
        on_delete="SET NULL",
        description="Started By",
    )
    opening_post = ManyToOne(
        "ForumPost",
        related_name="opened_topics",
        on_delete="SET NULL",
        description="Opening Post",
    )
    status = Selection(
        choices=POST_STATUSES,
        related_field="opening_post__status",
        store=True,
        description="Status",
    )
    state = Selection(
        choices=["Open", "Closed"],
        default="Open",
        required=True,
        description="Replies",
        hint="A closed topic stays readable but takes no new replies.",
    )
    pinned = Boolean(default=False, description="Pinned", hint="Pinned topics stay at the top of the forum.")
    tags = ManyToMany("ForumTag", through="ForumTopicTag", related_name="topics", description="Tags")
    view_count = Integer(default=0, readonly=True, description="Views")
    is_solved = Boolean(calculate="calc_is_solved", store=True, description="Solved")

    posts = OneToMany("ForumPost", related_name="topic", description="Posts")
    subscriptions = OneToMany("ForumSubscription", related_name="topic", description="Followers")

    reply_count = Integer(
        description="Replies",
        aggregate=Count("posts", filter=Q(status="Published", is_opening=False)),
        store=True,
    )
    last_activity_date = Datetime(
        description="Last Activity",
        aggregate=Max("posts__created_date", filter=Q(status="Published")),
        store=True,
    )
    score = Integer(related_field="opening_post__score", store=True, description="Votes")

    @Model.calculate("posts", "posts__is_accepted", "posts__status")
    async def calc_is_solved(self):
        for record in self:
            record.is_solved = any(p.is_accepted and p.status == "Published" for p in (record.posts or []))

    async def create(cls, records):
        for record in records:
            # DERIVED: the slug only decorates the URL (/forum/<forum>/<id>-<slug>); the id
            # is what resolves the topic, so it is always generated from the title.
            record["slug"] = slugify(record.get("title"))
        return await super().create(records)

    async def update(cls, records, **vals):
        if "title" in vals:
            # DERIVED, as in create. An old link still resolves (by id) and is redirected to
            # the new address.
            vals["slug"] = slugify(vals.get("title"))
        return await super().update(records, **vals)

    def path_in(self, forum):
        """This topic's address, given its (already loaded) forum."""
        tail = f"{self.id}-{self.slug}" if self.slug else str(self.id)
        return f"/forum/{forum.slug}/{tail}"

    async def public_path(self):
        await self.fetch_related("forum")
        return self.path_in(self.forum)

    # ------------------------------------------------------------------ member actions

    async def submit_topic(cls, forum, author, title, content, tag_ids=None, trusted=False):
        """Start a topic in `forum` as `author`. Returns the topic.

        The single way a topic comes into being from the site, so every rule a topic is
        subject to — bans, the posting rate, who may start topics, moderation — is applied
        in one place rather than by whichever route happens to call it.
        """
        title = (title or "").strip()
        if not title:
            raise UserError(t("Give your topic a title."))
        if len(title) > 255:
            raise UserError(t("The title is too long. Keep it under 255 characters."))
        if not (content or "").strip():
            raise UserError(t("Write something in your post before publishing it."))
        if forum.topic_policy == "Moderators Only" and not trusted:
            raise UserError(t("Only moderators can start topics in this forum."))
        await assert_may_post(author, trusted)

        status, hold_reason = await forum.initial_status(author, trusted)
        vals = {"forum": forum.id, "title": title, "author": author.id}
        if tag_ids:
            vals["tags"] = [["link", list(tag_ids)]]
        topic = (await cls.create(**vals))[0]
        # Creating the opening post is what links it to the topic (ForumPost.create).
        post = (
            await get_model("ForumPost").create(
                topic=topic.id,
                author=author.id,
                content=content.strip(),
                is_opening=True,
                status=status,
                hold_reason=hold_reason,
            )
        )[0]
        topic = await cls.filter(id=topic.id).first()
        # Whoever starts a topic hears about the replies to it.
        await get_model("ForumSubscription").follow(author, topic=topic)
        if status == "Published":
            await post.notify_subscribers()
        return topic

    async def accept_answer(self, post, actor, is_moderator=False):
        """Mark `post` as the answer that solved this question — or unmark it.

        Only in a Questions & Answers forum, only by the person who asked or a moderator,
        and only for a published answer in this topic. Choosing the answer already accepted
        withdraws it, so the one button both marks and unmarks. A question has at most one
        accepted answer: accepting another moves the mark.
        """
        await self.fetch_related("forum")
        if self.forum.forum_type != "Questions & Answers":
            raise UserError(t("Only a question can have an accepted answer."))
        if not is_moderator and (actor is None or actor.id != self.author_id):
            raise UserError(t("Only the person who asked can accept an answer."))
        if post.topic_id != self.id or post.is_opening or post.status != "Published":
            raise UserError(t("That answer can't be accepted."))
        ForumPost = get_model("ForumPost")
        if post.is_accepted:
            await post.update(is_accepted=False)
            return self
        previous = await ForumPost.filter(topic=self.id, is_accepted=True).all()
        if previous:
            await ForumPost.update(previous, is_accepted=False)
        await post.update(is_accepted=True)
        return self

    async def register_view(self):
        await self.update(view_count=(self.view_count) + 1)

    # ------------------------------------------------------------------ moderator actions

    async def action_close(self):
        if self.state == "Closed":
            raise UserError(t("This topic is already closed."))
        await self.update(state="Closed")

    async def action_reopen(self):
        if self.state == "Open":
            raise UserError(t("This topic is already open."))
        await self.update(state="Open")

    async def action_open_on_website(self):
        return {"type": "url", "url": await self.public_path(), "target": "new"}


class ForumTopicTag(Model):
    _verbose_name = "Forum Topic Tag"

    topic = ManyToOne("ForumTopic", related_name="topic_tags", on_delete="CASCADE", required=True)
    tag = ManyToOne("ForumTag", related_name="tag_topics", on_delete="CASCADE", required=True)
