# SPDX-License-Identifier: Apache-2.0
"""
Obsidian Theme module hooks.
"""

from fullfinity.engine.context import env_ctx
from fullfinity.engine.base import get_model


async def post_install():
    """Set this theme on websites that don't have a theme assigned."""
    env = env_ctx.get()
    Website = get_model("Website")
    WebsiteTheme = get_model("WebsiteTheme")

    # Get the obsidian theme
    theme = await WebsiteTheme.filter(identifier="website_obsidian_theme").first()
    if not theme:
        return

    # Find websites without a theme and set this one
    websites = await Website.filter(theme__isnull=True).all()
    for website in websites:
        website.theme = theme.id
        await website.save()
