# SPDX-License-Identifier: Apache-2.0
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
            # `include_archived`: an archived link is still present. Without it the check reads
            # "no link here" for one a site deliberately hid, so every upgrade builds a
            # replacement — putting it back in the navigation and leaving the hidden row
            # behind, one more each time.
            existing = await (
                WebsiteMenuItem.filter(menu__id__eq=menu.id, url__eq="/blog")
                .include_archived()
                .first()
            )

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

    await _retire_demo_post()


async def _retire_demo_post():
    """Archive the superseded demo post through Archive, so a demo blog shows a post in every
    status (a retired one is what Archive leaves behind; YAML cannot press a button)."""
    from fullfinity.engine.middleware import get_param

    if await get_param("demo") != "true":
        return
    post = await get_model("BlogPost").filter(identifier="demo_post_spring_catalogue").first()
    if post and post.status != "Archived":
        await post.action_archive()


async def pre_uninstall():
    """Remove the page sections a post's body is made of.

    A post's body is `WebPageLayout` rows hanging off `blog_post` — and that model belongs to
    CORE, which this module only extends. So uninstalling blog drops the `blog_post` column
    but leaves the rows, stripped of every field that gave them meaning and still carrying
    their `identifier`. Re-importing then skips them forever, because `apply_once` asks only
    whether the identifier exists: reinstalling the module gave posts back with no content,
    and no amount of updating or reinstalling could repair it.

    Runs in `pre_uninstall` because the tables and this module's columns are still there;
    by `post_uninstall` the `blog_post` column is gone and these rows can no longer be found.

    Deletes only what blog created. Sections belonging to a page are the website's and are
    removed by its own hook.
    """
    WebPageLayout = get_model("WebPageLayout")
    await WebPageLayout.filter().exclude(blog_post=None).delete()

    # The Blog link `post_install` put in every site menu points at a route this module
    # serves: left behind, it is a navigation item opening a 404 on every page of the site.
    # Any link to /blog goes with it, archived ones included — none can lead anywhere now.
    await get_model("WebsiteMenuItem").filter(url__eq="/blog").include_archived().delete()
