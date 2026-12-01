# SPDX-License-Identifier: Apache-2.0
"""
Crisp Theme - A modern, minimal business theme
"""

from fullfinity.engine.context import env_ctx
from fullfinity.engine.base import get_model


async def post_install():
    """Set this theme as default for websites without a theme."""
    env = env_ctx.get()
    Website = get_model("Website")
    WebsiteTheme = get_model("WebsiteTheme")

    # Find the crisp theme
    theme = await WebsiteTheme.filter(identifier="website_crisp_theme").first()
    if not theme:
        return

    # Find websites without a theme and set this as default
    websites = await Website.filter(theme__isnull=True).all()
    for website in websites:
        website.theme = theme.id
        await website.save()
