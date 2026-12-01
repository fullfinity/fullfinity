# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationForum(Model):
    """Site-wide forum rules. Everything that varies by board lives on the Forum itself."""

    __inherit__ = "Configuration"

    forum_report_threshold = Integer(
        default=3,
        description="Reports to Hide a Post",
        hint="Once this many members report the same post it is taken down until a moderator "
             "reviews it. 0 leaves every reported post up until a moderator acts.",
        groups=["forum_manager_group"],
    )
    forum_hourly_post_limit = Integer(
        default=20,
        description="Posts per Member per Hour",
        hint="How many topics and replies one member can post in an hour. Moderators are not "
             "limited. 0 turns the limit off.",
        groups=["forum_manager_group"],
    )
    forum_notify_by_email = Boolean(
        default=True,
        description="Email Followers",
        hint="Email members when a topic they follow gets a reply, or a forum they follow gets "
             "a new topic.",
        groups=["forum_manager_group"],
    )
