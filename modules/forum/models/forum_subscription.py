# SPDX-License-Identifier: Apache-2.0
import secrets

from fullfinity.engine.base import *


class ForumSubscription(Model):
    """A member following a forum (told about new topics) or a topic (told about replies).

    Exactly one of `forum` / `topic` is set. Each row carries its own unguessable token, so
    the unsubscribe link in an email works with one click and without signing in, and only
    ever ends the one subscription it was sent for.
    """

    _verbose_name = "Forum Follower"
    _order_by = ["created_date DESC"]
    _name_field = "contact"

    contact = ManyToOne("Contact", related_name="forum_subscriptions", required=True, on_delete="CASCADE", description="Member")
    forum = ManyToOne("Forum", related_name="subscriptions", on_delete="CASCADE", description="Forum")
    topic = ManyToOne("ForumTopic", related_name="subscriptions", on_delete="CASCADE", description="Topic")
    token = Char(max_length=64, unique=True, readonly=True, description="Unsubscribe Token")

    @Model.validate("forum", "topic")
    async def validate_target(self):
        if bool(self.forum_id) == bool(self.topic_id):
            raise ValidationError(t("Follow either a forum or a topic."))

    async def create(cls, records):
        for record in records:
            # DERIVED: the token is a secret the server mints; a caller never supplies one.
            record["token"] = secrets.token_urlsafe(32)
        return await super().create(records)

    async def _find(cls, contact, forum=None, topic=None):
        criteria = {"contact": contact.id}
        if topic is not None:
            criteria["topic"] = topic.id
        else:
            criteria["forum"] = forum.id
        return await cls.filter(**criteria).first()

    async def follow(cls, contact, forum=None, topic=None):
        """Follow a forum or a topic; following twice is the same as following once."""
        if contact is None:
            raise UserError(t("Sign in to follow."))
        existing = await cls._find(contact, forum=forum, topic=topic)
        if existing:
            return existing
        vals = {"contact": contact.id}
        if topic is not None:
            vals["topic"] = topic.id
        else:
            vals["forum"] = forum.id
        return (await cls.create(**vals))[0]

    async def unfollow(cls, contact, forum=None, topic=None):
        existing = await cls._find(contact, forum=forum, topic=topic)
        if existing:
            await existing.delete()

    async def is_following(cls, contact, forum=None, topic=None):
        if contact is None:
            return False
        return bool(await cls._find(contact, forum=forum, topic=topic))
