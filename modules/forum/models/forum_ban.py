# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ForumBan(Model):
    """A member barred from posting in the forums — for good, or until a date.

    Their existing posts are untouched (a moderator rejects those one by one if they should
    go); what a ban stops is anything new: topics, replies, votes and reports. Lifting it
    is deleting or archiving the row, so the history of who was barred, by whom and why
    stays readable for as long as anyone keeps it.
    """

    _verbose_name = "Forum Ban"
    _order_by = ["created_date DESC"]
    _name_field = "contact"

    contact = ManyToOne("Contact", related_name="forum_bans", required=True, on_delete="CASCADE", description="Member")
    reason = Text(description="Reason")
    banned_until = Datetime(description="Barred Until", hint="Leave blank to bar the member until the ban is lifted.")
    banned_by = ManyToOne(
        "User",
        related_name="forum_bans_issued",
        on_delete="SET NULL",
        description="Barred By",
        default=lambda self: get_current_user(self),
    )
    active = Boolean(default=True, description="Active")

    async def is_banned(cls, contact_id):
        """Is this contact barred right now?"""
        if not contact_id:
            return False
        bans = await cls.filter(contact=contact_id, active=True).all()
        now = utc_now()
        return any(ban.banned_until is None or ban.banned_until > now for ban in bans)

    async def ban(cls, contact, reason=None, until=None):
        """Bar `contact`. Banning someone already barred leaves the existing ban in place."""
        existing = await cls.filter(contact=contact.id, active=True).all()
        now = utc_now()
        for ban in existing:
            if ban.banned_until is None or ban.banned_until > now:
                return ban
        return (await cls.create(contact=contact.id, reason=reason, banned_until=until))[0]
