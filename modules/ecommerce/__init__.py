# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


async def post_update():
    """
    Retrofit a catalog that predates this module (or an upgrade that added the slug).

    Kept separate from `post_install` so an already-installed shop is repaired by a plain
    `-u ecommerce` — the products whose slugs were never generated are exactly the ones
    on databases where ecommerce was installed after the catalog existed, which by
    definition never run an install hook again.
    """
    await get_model("Product").backfill_website_slugs()


async def post_install():
    """
    Add a Shop menu item for all existing websites.
    """
    env = env_ctx.get()
    Website = get_model("Website")
    WebsiteMenu = get_model("WebsiteMenu")
    WebsiteMenuItem = get_model("WebsiteMenuItem")

    # A product created before this module existed carries no URL slug, and every
    # storefront link, the sitemap and the canonical tag are built from one.
    await get_model("Product").backfill_website_slugs()

    # Clear the composed shell so this module's header contribution takes effect. Local to
    # THIS worker; peers pick it up from the durable cache-version bump the install already
    # writes (see engine/db.py's rebuild path).
    import fullfinity.modules.core.routes.web as web_mod

    web_mod.invalidate_web_template_cache(env.db_name)

    websites = await Website.filter(active__eq=True).all()

    for website in websites:
        menus = await WebsiteMenu.filter(website__id__eq=website.id).all()

        for menu in menus:
            # `include_archived`: an archived link is still present. Without it the check reads
            # "no link here" for one a site deliberately hid, so every upgrade builds a
            # replacement — putting it back in the navigation and leaving the hidden row
            # behind, one more each time.
            existing = await WebsiteMenuItem.filter(
                menu__id__eq=menu.id,
                url__eq="/shop",
            ).include_archived().first()

            if not existing:
                items = (
                    await WebsiteMenuItem.filter(
                        menu__id__eq=menu.id,
                        parent__isnull=True,
                    )
                    .order_by("sequence DESC")
                    .limit(1)
                    .all()
                )

                max_sequence = items[0].sequence if items else 0

                await WebsiteMenuItem.create(
                    menu=menu.id,
                    label="Shop",
                    url="/shop",
                    sequence=max_sequence + 10,
                )


async def pre_uninstall():
    """
    Clean up shop menu items before uninstalling ecommerce.
    """
    env = env_ctx.get()
    WebsiteMenuItem = get_model("WebsiteMenuItem")

    # Clear the composed shell so the cart stops rendering. Local to THIS worker; peers pick
    # it up from the durable cache-version bump the uninstall already writes.
    import fullfinity.modules.core.routes.web as web_mod

    web_mod.invalidate_web_template_cache(env.db_name)

    # `include_archived` here too, for the mirror reason: uninstall must leave nothing behind,
    # and a hidden Shop link is still this module's row. Without it, a site that had hidden the
    # link keeps it in the database after the app is gone — and it reappears in the navigation
    # the moment anyone un-archives it.
    shop_items = await WebsiteMenuItem.filter(url__eq="/shop").include_archived().all()
    for item in shop_items:
        await item.delete()
