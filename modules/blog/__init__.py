from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


async def post_install():
    """
    Create a Blog menu item for all existing websites after module install.
    """
    env = env_ctx.get()
    Website = get_model("Website")
    WebsiteMenu = get_model("WebsiteMenu")
    WebsiteMenuItem = get_model("WebsiteMenuItem")

    # Get all active websites
    websites = await Website.filter(active__eq=True).all()

    for website in websites:
        # Get all menus for this website
        menus = await WebsiteMenu.filter(
            website__id__eq=website.id,
        ).all()

        for menu in menus:
            # Check if blog menu item already exists
            existing = await WebsiteMenuItem.filter(menu__id__eq=menu.id, url__eq="/blog").first()

            if not existing:
                # Find the highest sequence to add blog at the end
                items = (
                    await WebsiteMenuItem.filter(menu__id__eq=menu.id, parent__isnull=True)
                    .order_by("sequence DESC")
                    .limit(1)
                    .all()
                )

                max_sequence = items[0].sequence if items else 0

                # Create blog menu item
                await WebsiteMenuItem.create(
                    menu=menu.id,
                    label="Blog",
                    url="/blog",
                    sequence=max_sequence + 10,
                )
