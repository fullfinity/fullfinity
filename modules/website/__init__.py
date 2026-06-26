# Website module install/uninstall hooks
from fullfinity.engine.context import env_ctx
from fullfinity.engine.base import get_model


async def post_update():
    """Run post_install logic again on updates."""
    await post_install()


async def pre_uninstall():
    """
    Clean up website-specific data before uninstalling.
    Deletes all non-system pages and their associated layout entries.
    System pages (like login) are preserved as they belong to core.
    """
    env = env_ctx.get()
    WebPage = get_model("WebPage")
    WebPageLayout = get_model("WebPageLayout")

    non_system_pages = await WebPage.filter(is_system__neq=True).all()
    for page in non_system_pages:
        layouts = await WebPageLayout.filter(page__id__eq=page.id).all()
        for layout in layouts:
            await layout.delete()
        await page.delete()


async def post_install():
    """
    Wire up structural references on the default website:
    - footer_template
    - homepage
    - default_menu
    """
    env = env_ctx.get()
    Website = get_model("Website")
    WebPage = get_model("WebPage")

    default_website = await Website.filter(is_default__eq=True).first()
    if not default_website:
        default_website = await Website.filter().first()

    if not default_website:
        return

    updated = False

    # Link footer template
    WebsiteSectionTemplate = get_model("WebsiteSectionTemplate")
    footer_template = await WebsiteSectionTemplate.filter(
        identifier__eq="footer",
        category__eq="Footer",
    ).first()
    if footer_template and not default_website.footer_template:
        default_website.footer_template = footer_template.id
        updated = True

    # Link homepage
    if not default_website.homepage:
        home_page = await WebPage.filter(slug="", website=default_website.id).first()
        if home_page:
            default_website.homepage = home_page.id
            updated = True

    # Link main navigation menu
    if not default_website.default_menu:
        WebsiteMenu = get_model("WebsiteMenu")
        main_menu = await WebsiteMenu.filter(website=default_website.id).first()
        if main_menu:
            default_website.default_menu = main_menu.id
            updated = True

    if updated:
        await default_website.save()

    # Clear template cache
    import fullfinity.engine.core.routes.web as web_mod

    web_mod._base_template_cache = None
