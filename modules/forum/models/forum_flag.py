# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._constants import FLAG_REASONS, FLAG_STATES


class ForumFlag(Model):
    """A member's report that a post breaks the rules.

    Reports stay Open until a moderator rules on the post: approving it dismisses them,
    rejecting it upholds them. Once enough members report the same post it is taken down for
    review on its own (Configuration → Forum → "Reports to Hide a Post"), so a spam wave does
    not have to wait for a moderator to be awake.
    """

    _verbose_name = "Forum Report"
    _order_by = ["created_date DESC"]
    _name_field = "reason"
    # Nothing locks: the outcome is written by the moderator's ruling on the post (approve
    # dismisses, reject upholds) — the report itself records no decision a user could undo.
    _controlled_edits = []

    post = ManyToOne("ForumPost", related_name="flags", required=True, on_delete="CASCADE", description="Post")
    forum = ManyToOne(
        "Forum",
        related_name="flags",
        related_field="post__topic__forum",
        store=True,
        on_delete="CASCADE",
        description="Forum",
    )
    reporter = ManyToOne("Contact", related_name="forum_flags", on_delete="SET NULL", description="Reported By")
    reason = Selection(choices=FLAG_REASONS, default="Something Else", required=True, description="Reason")
    note = Text(description="Details")
    state = Selection(choices=FLAG_STATES, default="Open", required=True, readonly=True, description="Outcome")

    async def action_view_post(self):
        return await get_action(model="ForumPost", record_id=self.post_id)
