# SPDX-License-Identifier: Apache-2.0
"""Prime theme module hooks."""

from fullfinity.engine.context import env_ctx
from fullfinity.engine.base import get_model


async def post_install():
    """Adopt this theme on any website that has none yet.

    Only sites with no theme at all — installing a theme never takes a site away from the
    one it is already using.
    """
    env = env_ctx.get()
    Website = get_model("Website")
    WebsiteTheme = get_model("WebsiteTheme")

    theme = await WebsiteTheme.filter(identifier="website_prime_theme").first()
    if not theme:
        return

    for website in await Website.filter(theme__isnull=True).all():
        website.theme = theme.id
        await website.save()
