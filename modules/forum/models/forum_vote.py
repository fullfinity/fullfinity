# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ForumVote(Model):
    """One member's vote on one post: +1, or -1 where the forum allows it.

    A post's score is the database's sum of these rows (`ForumPost.score`), never a counter
    nudged up and down — a counter drifts the first time two votes race, a sum cannot.
    """

    _verbose_name = "Forum Vote"
    _unique_together = [("post", "voter")]

    post = ManyToOne("ForumPost", related_name="votes", required=True, on_delete="CASCADE", description="Post")
    voter = ManyToOne("Contact", related_name="forum_votes", required=True, on_delete="CASCADE", description="Voter", searchable=True)
    value = Integer(required=True, description="Vote")

    @Model.validate("value")
    async def validate_value(self):
        if self.value not in (1, -1):
            raise UserError(t("A vote is either up or down."))

    async def cast(cls, post, voter, value):
        """Record `voter`'s vote on `post` and return the post's new score.

        Voting the same way twice withdraws the vote, so one button both casts and takes back.
        A Discussions forum only has likes: a member can like a post, not vote it down.
        """
        if voter is None:
            raise UserError(t("Sign in to vote."))
        if value not in (1, -1):
            raise UserError(t("A vote is either up or down."))
        if post.status != "Published":
            raise UserError(t("You can only vote on published posts."))
        if post.author_id == voter.id:
            raise UserError(t("You can't vote on your own post."))
        await post.fetch_related("forum")
        if value == -1 and post.forum.forum_type != "Questions & Answers":
            raise UserError(t("Posts in this forum can be liked, not voted down."))

        existing = await cls.filter(post=post.id, voter=voter.id).first()
        if existing and existing.value == value:
            await existing.delete()
            mine = 0
        elif existing:
            await existing.update(value=value)
            mine = value
        else:
            await cls.create(post=post.id, voter=voter.id, value=value)
            mine = value
        fresh = await get_model("ForumPost").filter(id=post.id).first()
        return {"score": fresh.score, "mine": mine}
