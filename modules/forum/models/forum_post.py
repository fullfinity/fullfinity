# SPDX-License-Identifier: Apache-2.0
import logging

from fullfinity.engine.base import *

from ._constants import FLAG_REASONS, HOLD_REASONS, POST_STATUSES
from ._format import plain_excerpt, render_post_html
from ._posting import assert_may_post

logger = logging.getLogger(__name__)


class ForumPost(Model):
    """One message in a topic — the opening post, or a reply (an answer, in a Q&A forum).

    Moderation is a property of the post: Pending posts are visible only to their author and
    to moderators, Rejected posts to moderators only. Status changes go through the actions
    below — never a raw write — because each one carries consequences a bare field edit
    would skip: subscribers are emailed when a post goes live, open reports are settled when
    a moderator rules on them, and a rejected answer stops being the accepted one.
    """

    _verbose_name = "Forum Post"
    _order_by = ["created_date ASC", "id ASC"]
    _name_field = "topic"
    # Nothing locks: the status is moderation, not a lifecycle — a rejected post can be
    # approved again, a published one held back by reports, and its author keeps editing a live
    # post (`edit_by_author` already refuses a rejected one).
    _controlled_edits = []

    topic = ManyToOne("ForumTopic", related_name="posts", required=True, on_delete="CASCADE", description="Topic")
    forum = ManyToOne(
        "Forum",
        related_name="posts",
        related_field="topic__forum",
        store=True,
        on_delete="CASCADE",
        description="Forum",
    )
    author = ManyToOne("Contact", related_name="forum_posts", on_delete="SET NULL", description="Author")
    content = Text(required=True, description="Message", searchable=True)
    parent = ManyToOne(
        "ForumPost",
        related_name="replies",
        on_delete="SET NULL",
        description="In Reply To",
    )
    is_opening = Boolean(default=False, readonly=True, description="Opening Post")
    is_accepted = Boolean(
        default=False,
        readonly=True,
        description="Accepted Answer",
        hint="The answer the person who asked marked as the one that solved their question.",
    )
    status = Selection(choices=POST_STATUSES, default="Pending", required=True, readonly=True, description="Status")
    hold_reason = Selection(
        choices=HOLD_REASONS,
        readonly=True,
        description="Held Because",
        hint="Why the post is waiting for a moderator.",
    )
    moderated_by = ManyToOne(
        "User",
        related_name="forum_moderated_posts",
        on_delete="SET NULL",
        readonly=True,
        description="Reviewed By",
    )
    moderated_date = Datetime(readonly=True, description="Reviewed On")
    edited_date = Datetime(readonly=True, description="Last Edited")
    # Set once the post's subscribers have been told about it, so approving a post that was
    # published, reported and approved again does not email everyone a second time.
    notified = Boolean(default=False, readonly=True, description="Subscribers Notified")

    votes = OneToMany("ForumVote", related_name="post", description="Votes")
    flags = OneToMany("ForumFlag", related_name="post", description="Reports")
    score = Integer(aggregate=Sum("votes__value"), store=True, description="Votes")
    open_flag_count = Integer(
        aggregate=Count("flags", filter=Q(state="Open")),
        store=False,
        description="Open Reports",
    )

    async def create(cls, records):
        result = await super().create(records)
        # An opening post IS its topic's opening post: the link is derived here, from the
        # one fact that decides it, rather than written separately by each caller.
        Topic = get_model("ForumTopic")
        for post in result:
            if post.is_opening:
                topic = await Topic.filter(id=post.topic_id).first()
                if topic and not topic.opening_post_id:
                    await topic.update(opening_post=post.id)
        return result

    # ------------------------------------------------------------------ member actions

    async def submit_reply(cls, topic, author, content, parent=None, trusted=False):
        """Reply to `topic` as `author`. Returns the post (which may be Pending)."""
        if not (content or "").strip():
            raise UserError(t("Write something in your reply before posting it."))
        await topic.fetch_related("forum")
        if topic.status != "Published":
            raise UserError(t("This topic isn't open for replies."))
        if topic.state == "Closed" and not trusted:
            raise UserError(t("This topic is closed to new replies."))
        if parent is not None and parent.topic_id != topic.id:
            parent = None
        await assert_may_post(author, trusted)

        status, hold_reason = await topic.forum.initial_status(author, trusted)
        post = (
            await cls.create(
                topic=topic.id,
                author=author.id,
                content=content.strip(),
                parent=parent.id if parent is not None else None,
                status=status,
                hold_reason=hold_reason,
            )
        )[0]
        await get_model("ForumSubscription").follow(author, topic=topic)
        if status == "Published":
            await post.notify_subscribers()
        return post

    async def edit_by_author(self, author, content):
        """The author rewrites their own post."""
        if author is None or author.id != self.author_id:
            raise UserError(t("You can only edit your own posts."))
        if self.status == "Rejected":
            raise UserError(t("This post was removed by a moderator and can't be edited."))
        if not (content or "").strip():
            raise UserError(t("A post can't be empty."))
        await self.update(content=content.strip(), edited_date=utc_now())

    async def delete_by_author(self, author):
        """The author withdraws their own post. Returns the topic when it went with it.

        An opening post takes its topic with it — but only while nobody else has replied:
        once others have written in the thread, removing the question would orphan their
        answers, so that becomes a moderator's decision.
        """
        if author is None or author.id != self.author_id:
            raise UserError(t("You can only delete your own posts."))
        await self.fetch_related("topic")
        topic = self.topic
        if not self.is_opening:
            await self.delete()
            return None
        others = await type(self).filter(
            Q(topic=topic.id) & Q(is_opening=False) & ~Q(author=author.id)
        ).first()
        if others:
            raise UserError(t("Others have replied to this topic, so it can't be deleted. Ask a moderator to remove it."))
        await topic.delete()
        return topic

    async def report(self, reporter, reason, note=None):
        """A member reports this post. Enough reports take it down until a moderator looks."""
        if reporter is None:
            raise UserError(t("Sign in to report a post."))
        if reporter.id == self.author_id:
            raise UserError(t("You can't report your own post."))
        ForumFlag = get_model("ForumFlag")
        existing = await ForumFlag.filter(post=self.id, reporter=reporter.id, state="Open").first()
        if existing:
            return existing
        flag = (
            await ForumFlag.create(
                post=self.id,
                reporter=reporter.id,
                reason=reason if reason in FLAG_REASONS else "Something Else",
                note=(note or "").strip()[:2000] or None,
            )
        )[0]
        threshold = await get_model("Configuration").get_config("forum_report_threshold")
        if threshold and threshold > 0 and self.status == "Published":
            open_count = await ForumFlag.filter(post=self.id, state="Open").count()
            if open_count >= threshold:
                await self.update(status="Pending", hold_reason="Reported by Members")
        return flag

    # ------------------------------------------------------------------ moderation

    async def _settle_flags(self, outcome):
        ForumFlag = get_model("ForumFlag")
        open_flags = await ForumFlag.filter(post=self.id, state="Open").all()
        if open_flags:
            await ForumFlag.update(open_flags, state=outcome)

    async def action_approve(self):
        """Publish the post and dismiss any reports against it."""
        if self.status == "Published" and not self.open_flag_count:
            raise UserError(t("This post is already published."))
        await self.update(
            status="Published",
            hold_reason=None,
            moderated_by=await get_current_user(self),
            moderated_date=utc_now(),
        )
        await self._settle_flags("Dismissed")
        await self.notify_subscribers()
        return {"type": "notify", "color": "green", "message": t("Post published.")}

    async def action_reject(self):
        """Take the post down and uphold any reports against it."""
        if self.status == "Rejected":
            raise UserError(t("This post is already rejected."))
        await self.update(
            status="Rejected",
            hold_reason=None,
            moderated_by=await get_current_user(self),
            moderated_date=utc_now(),
        )
        await self._settle_flags("Upheld")
        # A removed answer can't go on being the one that solved the question.
        if self.is_accepted:
            await self.update(is_accepted=False)
        return {"type": "notify", "color": "orange", "message": t("Post rejected.")}

    async def action_reject_and_ban(self):
        """Reject the post and bar its author from posting anywhere in the forums."""
        await self.fetch_related("author")
        if not self.author:
            raise UserError(t("This post has no author to bar."))
        if self.status != "Rejected":
            await self.action_reject()
        await get_model("ForumBan").ban(self.author, reason=t("Barred while reviewing a post."))
        return {
            "type": "notify",
            "color": "orange",
            "message": t("Post rejected and {name} barred from the forums.", name=self.author.name),
        }

    async def action_open_on_website(self):
        await self.fetch_related("topic")
        path = await self.topic.public_path()
        return {"type": "url", "url": f"{path}#post-{self.id}", "target": "new"}

    # ------------------------------------------------------------------ notifications

    async def notify_subscribers(self):
        """Email everyone following this post's topic (a reply) or forum (a new topic).

        Runs once per post, when it first goes live — whether that is at submission or when
        a moderator approves it. Never raises: the post is published either way, and a mail
        problem must not undo a moderator's decision or lose a member's reply.
        """
        if self.status != "Published" or self.notified:
            return
        await self.update(notified=True)
        if not await get_model("Configuration").get_config("forum_notify_by_email"):
            return
        try:
            await self._send_notifications()
        except Exception:
            logger.exception("Forum post %s is published, but notifying its subscribers failed.", self.id)

    async def _send_notifications(self):
        await self.fetch_related("topic", "author")
        topic = self.topic
        await topic.fetch_related("forum")
        forum = topic.forum

        ForumSubscription = get_model("ForumSubscription")
        if self.is_opening:
            subscriptions = await ForumSubscription.filter(forum=forum.id).prefetch_related("contact").all()
        else:
            subscriptions = await ForumSubscription.filter(topic=topic.id).prefetch_related("contact").all()
        recipients = {}
        for sub in subscriptions:
            contact = sub.contact
            if not contact or not contact.email or contact.id == self.author_id:
                continue
            recipients.setdefault(contact.id, (contact, sub))
        if not recipients:
            return

        template = await get_model("EmailTemplate").filter(identifier="forum_new_post_email").first()
        if not template:
            logger.warning("The forum notification email template is missing; nobody was notified of post %s.", self.id)
            return

        base = await forum.site_base_url()
        topic_url = f"{base}{topic.path_in(forum)}#post-{self.id}"
        OutgoingMailServer = get_model("OutgoingMailServer")
        for contact, sub in recipients.values():
            rendered = await template.render_template(
                template,
                "ForumPost",
                self.id,
                extra_context={
                    "recipient_name": contact.name or "",
                    "author_name": self.author.name if self.author else "",
                    "topic_title": topic.title,
                    "forum_name": forum.name,
                    "is_new_topic": self.is_opening,
                    "post_html": render_post_html(self.content),
                    "post_excerpt": plain_excerpt(self.content, 140),
                    "topic_url": topic_url,
                    "unsubscribe_url": f"{base}/forum/unsubscribe/{sub.token}",
                },
            )
            await OutgoingMailServer.send_email(
                author=None,
                contact_emails=[contact.email],
                subject=rendered["subject"],
                body=rendered["content"],
                attachments=[],
                tracking_identifier=f"forum_post_{self.id}_{contact.id}",
                layout="Branded",
                model="ForumPost",
                document=self.id,
                contacts=[contact.id],
            )
