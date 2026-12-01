# SPDX-License-Identifier: Apache-2.0
import re

from fullfinity.engine.base import *

from ._format import slugify

# Second path segments the forum's own routes use under /forum/. A forum named after one of
# them would be unreachable — its URL would be answered by the route, not by the forum.
RESERVED_SLUGS = {"post", "topic", "unsubscribe", "subscriptions", "new", "search", "tag"}


class Forum(Model):
    """A board on the website where members start topics and reply to each other.

    Everything that decides how a forum behaves lives on the forum itself, not on a global
    setting: one install routinely runs a moderated support Q&A next to an open community
    board and a staff-only announcements channel, and those differ in exactly these choices.
    """

    _verbose_name = "Forum"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, index=True, description="Name")
    slug = Char(
        max_length=255,
        unique=True,
        required=True,
        calculate="compute_slug",
        store=True,
        readonly=False,
        description="URL Slug",
        hint="The forum's address: /forum/<slug>.",
    )
    description = Text(description="Description", hint="Shown under the forum's name on the forum index.")
    sequence = Integer(default=10, description="Sequence")
    active = Boolean(default=True, description="Active")
    website = ManyToOne(
        "Website",
        related_name="forums",
        on_delete="CASCADE",
        description="Website",
        hint="Leave blank to show the forum on every website.",
    )

    forum_type = Selection(
        choices=["Discussions", "Questions & Answers"],
        default="Discussions",
        required=True,
        description="Format",
        hint="Discussions read top to bottom in the order they were written. In Questions & "
             "Answers, replies are answers: members vote them up or down and the person who "
             "asked marks the one that solved it.",
    )
    visibility = Selection(
        choices=["Everyone", "Signed-in Members"],
        default="Everyone",
        required=True,
        description="Who Can Read",
        hint="Signed-in Members keeps the forum and its topics off the public site and out of "
             "search engines.",
    )
    topic_policy = Selection(
        choices=["Any Member", "Moderators Only"],
        default="Any Member",
        required=True,
        description="Who Can Start Topics",
        hint="Moderators Only suits an announcements board: members can still reply.",
    )
    moderation = Selection(
        choices=["Publish Immediately", "Review New Members", "Review Every Post"],
        default="Review New Members",
        required=True,
        description="Moderation",
        hint="Review New Members holds a member's posts until a moderator has approved one of "
             "them, then trusts them from then on.",
    )

    topics = OneToMany("ForumTopic", related_name="forum", description="Topics")
    subscriptions = OneToMany("ForumSubscription", related_name="forum", description="Followers")

    topic_count = Integer(
        description="Topics",
        aggregate=Count("topics", filter=Q(status="Published")),
        store=False,
    )
    post_count = Integer(
        description="Posts",
        aggregate=Count("posts", filter=Q(status="Published")),
        store=False,
    )
    pending_count = Integer(
        description="Awaiting Review",
        aggregate=Count("posts", filter=Q(status="Pending")),
        store=False,
    )
    last_activity_date = Datetime(
        description="Last Activity",
        aggregate=Max("topics__last_activity_date", filter=Q(status="Published")),
        store=False,
    )

    @Model.validate("slug")
    async def validate_slug(self):
        if not self.slug:
            return
        if not re.match(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", self.slug):
            raise UserError(t("Slug must contain only lowercase letters, numbers, and hyphens"))
        if self.slug in RESERVED_SLUGS:
            raise UserError(t("This slug is used by the forum itself. Choose another one."))

    @Model.calculate("name")
    async def compute_slug(self):
        """The address starts from the name; once it has one, renaming never moves it."""
        for record in self:
            record.slug = record.slug or slugify(record.name)

    # ------------------------------------------------------------------ behaviour

    def public_path(self):
        return f"/forum/{self.slug}"

    async def site_base_url(self):
        """Where this forum's links point when they leave the site (an email).

        The forum's own website when it has a domain — a member who follows a topic on the
        support site must land back on the support site — else the install's public URL.
        """
        await self.fetch_related("website")
        if self.website and self.website.domain:
            domain = self.website.domain.strip().rstrip("/")
            if domain:
                return domain if domain.startswith(("http://", "https://")) else f"https://{domain}"
        from fullfinity.engine.middleware import get_base_url

        return (await get_base_url() or "").rstrip("/")

    async def initial_status(self, author, trusted=False):
        """(status, hold reason) a new post by `author` starts in.

        `trusted` is the caller's statement that the author moderates this forum; their own
        posts are never held for their own review.
        """
        if trusted or self.moderation == "Publish Immediately":
            return "Published", None
        if self.moderation == "Review Every Post":
            return "Pending", "Every Post Reviewed"
        # Review New Members: one approved post anywhere on the site earns trust. Per site,
        # not per forum — a member a moderator has already vouched for is the same person
        # in the next board over.
        approved = await get_model("ForumPost").filter(author=author.id, status="Published").first()
        if approved:
            return "Published", None
        return "Pending", "New Member"

    # ------------------------------------------------------------------ backend actions

    async def action_view_topics(self):
        return await get_action(identifier="forum_topic_action", global_filter=f"Q(forum={self.id})")

    async def action_view_pending(self):
        return await get_action(
            identifier="forum_moderation_action",
            global_filter=f"Q(forum={self.id}) & Q(status='Pending')",
        )

    async def action_open_on_website(self):
        return {"type": "url", "url": self.public_path(), "target": "new"}
