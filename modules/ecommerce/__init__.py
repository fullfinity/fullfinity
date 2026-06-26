from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


async def post_install():
    """
    Add a Shop menu item for all existing websites.
    """
    env = env_ctx.get()
    Website = get_model("Website")
    WebsiteMenu = get_model("WebsiteMenu")
    WebsiteMenuItem = get_model("WebsiteMenuItem")

    # Clear template cache so extensions take effect
    import fullfinity.engine.core.routes.web as web_mod

    web_mod._base_template_cache = None

    websites = await Website.filter(active__eq=True).all()

    for website in websites:
        menus = await WebsiteMenu.filter(website__id__eq=website.id).all()

        for menu in menus:
            existing = await WebsiteMenuItem.filter(
                menu__id__eq=menu.id,
                url__eq="/shop",
            ).first()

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

    # Clear template cache
    import fullfinity.engine.core.routes.web as web_mod

    web_mod._base_template_cache = None

    shop_items = await WebsiteMenuItem.filter(url__eq="/shop").all()
    for item in shop_items:
        await item.delete()
