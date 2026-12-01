# SPDX-License-Identifier: Apache-2.0
"""The checks every new post passes, whatever route it arrives through."""

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

_RATE_WINDOW_SECONDS = 3600


async def assert_may_post(author, trusted=False):
    """Raise when `author` may not post right now: barred from the forums, or posting faster
    than the site allows. Moderators (`trusted`) are subject to neither."""
    if author is None:
        raise UserError(t("Sign in to post in the forum."))
    if trusted:
        return
    if await get_model("ForumBan").is_banned(author.id):
        raise UserError(t("Your account can't post in the forums."))

    limit = await get_model("Configuration").get_config("forum_hourly_post_limit")
    if not limit or limit <= 0:
        return
    # A rolling hour per member. A shared counter (not a query over posts) because the
    # check has to hold across workers and must cost nothing on the normal path.
    store = env_ctx.get().valstore("forum")
    key = f"post_rate:{author.id}"
    if await store.hit(key, limit, _RATE_WINDOW_SECONDS):
        raise UserError(t("You're posting faster than this forum allows. Please wait a while and try again."))
