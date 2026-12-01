# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


async def post_install():
    """Add an 'Events' item to every website's navigation menu (idempotent)."""
    env = env_ctx.get()
    Website = get_model("Website")
    WebsiteMenu = get_model("WebsiteMenu")
    WebsiteMenuItem = get_model("WebsiteMenuItem")

    websites = await Website.filter(active__eq=True).all()
    for website in websites:
        menus = await WebsiteMenu.filter(website__id__eq=website.id).all()
        for menu in menus:
            # `include_archived`: an archived link is still present. Without it the check reads
            # "no link here" for one a site deliberately hid, so every upgrade builds a
            # replacement — putting it back in the navigation and leaving the hidden row
            # behind, one more each time.
            existing = await (
                WebsiteMenuItem.filter(menu__id__eq=menu.id, url__eq="/events")
                .include_archived()
                .first()
            )
            if existing:
                continue
            items = (
                await WebsiteMenuItem.filter(menu__id__eq=menu.id, parent__isnull=True)
                .order_by("sequence DESC").limit(1).all()
            )
            max_sequence = items[0].sequence if items else 0
            await WebsiteMenuItem.create(
                menu=menu.id, label="Events", url="/events", sequence=max_sequence + 10,
            )
