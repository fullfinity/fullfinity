# SPDX-License-Identifier: Apache-2.0
"""Theme module hooks."""

from fullfinity.engine.base import get_model


async def post_install():
    """Adopt this theme, with its header and footer, on every website that has none yet."""
    await get_model("WebsiteTheme").adopt_on_sites_without_one("website_business_theme")


async def post_update():
    """Finish adopting it on a site an earlier install gave the theme but not its chrome."""
    await post_install()
