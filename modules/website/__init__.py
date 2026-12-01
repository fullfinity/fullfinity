# SPDX-License-Identifier: Apache-2.0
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

    # Release the homepage pointers first: a page a website points at refuses to be deleted
    # (see `WebPageWebsite.delete`), and that guard exists to stop someone taking `/` away
    # from a live site — not to stand between this module and its own removal.
    await get_model("Website").filter().update(homepage=None)

    non_system_pages = await WebPage.filter(is_system__neq=True).all()
    if non_system_pages:
        page_ids = [page.id for page in non_system_pages]
        await WebPageLayout.filter(page__in=page_ids).delete()
        await WebPage.filter(id__in=page_ids).delete()

    # `WebPageLayout` and `WebsiteTheme` are CORE models that this module extends, so their
    # tables outlive it — only the columns website added are dropped. Anything left behind is
    # a husk: an id and an `identifier`, with every field that gave it meaning gone. That is
    # not merely untidy. Re-import asks `apply_once` whether the identifier exists, sees the
    # husk, and skips it, so a record destroyed this way can never be recreated — not by
    # reinstalling, not by updating. Sweeping them here is what keeps uninstall reversible.
    #
    # A section with no page is one that hung off something else (a post, a lesson) whose own
    # module should have taken it. Taking it here too is deliberate belt-and-braces: the cost
    # of a stray delete is a demo record that re-imports, and the cost of missing one is a
    # record that never comes back.
    await WebPageLayout.filter(page=None).delete()
    await get_model("WebsiteTheme").filter().delete()


async def _seed_starter_homepage(website):
    """Put a coming-soon section on a homepage that has none — and NEVER on one that has.

    A page record with no sections is not a starting point: it is a URL that renders nothing,
    which is what made a fresh install answer its own root with a 500. So the homepage gets
    one section to be, and to edit.

    This CANNOT be a `data/` record, and shipping it as one is what put a second hero on the
    demo site. A data record is created or updated by its identifier alone — the importer has
    no way to ask "does this page already have content?", so on every database that had built
    its homepage already, the update simply added another section below the owner's own. The
    condition is the whole feature, and only code can express it.

    Runs on install AND update (`post_update` calls `post_install`), so it stays idempotent by
    the same condition: the second run finds the section it made the first time and does
    nothing. The copy is English; the section template renders it through `t()`, so a catalog
    entry translates it, and it is in any case the first thing an owner replaces.
    """
    if not website:
        return
    await website.fetch_related("homepage")
    homepage = website.homepage
    if not homepage:
        return
    if await get_model("WebPageLayout").filter(page=homepage.id).exists():
        return

    section = await get_model("WebPageLayout").create_from_template(
        "hero_centered", page_id=homepage.id, order=1
    )
    await section.update(
        name="Coming Soon",
        settings_data={
            "heading": "Coming soon",
            "subheading": "We're putting the finishing touches on our new site. Check back shortly.",
            "background_image": "",
            "overlay_opacity": 0,
            "show_buttons": False,
        },
    )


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
    # Prefer THIS module's copy, never a theme's private one. Every theme ships its own record
    # for the "footer" identifier, so a bare .first() can store a theme-owned id — and the
    # chrome picker dedupes by identifier and lists the base copy, so a site holding a theme's
    # id matches no option and the control renders "None" while the column is in fact set. It
    # also dangles the moment that theme is uninstalled. `resolve_chrome` in the theme
    # activation wizard already avoids exactly this; the installer never got the same guard.
    website_module = await get_model("Module").filter(identifier__eq="website").first()
    footer_candidates = await WebsiteSectionTemplate.filter(
        identifier__eq="footer",
        slot__eq="Footer",
    ).all()
    footer_template = next(
        (c for c in footer_candidates
         if website_module and c.source_module_id == website_module.id),
        footer_candidates[0] if footer_candidates else None,
    )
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

    await _seed_starter_homepage(default_website)

    # Clear the composed shell so this module's contributions take effect. Local to THIS
    # worker; peers pick it up from the durable cache-version bump the install already writes.
    import fullfinity.modules.core.routes.web as web_mod

    web_mod.invalidate_web_template_cache(env.db_name)
