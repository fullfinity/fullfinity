# SPDX-License-Identifier: Apache-2.0
"""Website data migrations — hooks referenced by this module's schema-change ledger
(schema_changes.yaml). Each hook takes ``env`` and is a no-op where it doesn't apply, so it
replays safely once per database via the id clock."""

import logging

logger = logging.getLogger(__name__)


async def remove_shipped_signin_menu_item(env):
    """Delete the "Sign in" navigation entry this module used to ship.

    Every header renders its own account control, so a menu item pointing at ``/app``
    duplicated it: a logged-out site showed "Sign in" twice, side by side. The portal had
    already noticed and filtered that exact URL out of its own navigation, which is why
    website pages never got the same treatment.

    The entry is no longer shipped, but ``apply_once`` seed records are not re-imported, so
    dropping it from the data file fixes only NEW databases. Existing ones keep the
    duplicate until it is removed here.

    Deliberately narrow: it removes the record only while it still looks like the one we
    shipped — our identifier, still pointing at ``/app``. If someone repointed or renamed
    it they have adopted it as their own menu entry, and deleting it would be us throwing
    away their work to fix our mistake. Filtering it at render was rejected for the same
    reason: it silently swallowed a menu item the user had deliberately created.
    """
    MenuItem = env.model_cache.get("WebsiteMenuItem")
    if MenuItem is None:
        return
    shipped = await MenuItem.filter(identifier="nav_signin", url="/app").all()
    if not shipped:
        return
    await MenuItem.delete(shipped)
    logger.info(
        "Removed %d shipped 'Sign in' navigation item(s) that duplicated the header's "
        "own account control.",
        len(shipped),
    )


async def restore_stranded_faq_items(env):
    """Move FAQ content onto the key the FAQ template actually reads.

    The base module declared the repeater as ``items`` in its schema while its own markup
    looped over ``settings.questions`` — so the editor saved to one key and the template
    rendered from another, and a base-themed site's FAQ came out empty no matter what was
    typed in. All three themes were self-consistent on ``questions``; the base schema was
    the odd one out, and it is now corrected to match.

    ``items`` is a poor key for this regardless: ``settings`` is a dict, so ``settings.items``
    in Jinja resolves to the dict's ``items`` METHOD rather than the value, and the section
    fails to render with "'builtin_function_or_method' object is not iterable".

    Narrow and idempotent: only FAQ sections, only when ``items`` holds something and
    ``questions`` does not.
    """
    PageSection = env.model_cache.get("WebsitePageSection")
    if PageSection is None:
        return
    sections = await PageSection.filter(template_identifier="faq").all()
    restored = 0
    for section in sections:
        data = section.settings_data or {}
        if not data.get("items") or data.get("questions"):
            continue
        merged = dict(data)
        merged["questions"] = merged.pop("items")
        await section.update(settings_data=merged)
        restored += 1
    if restored:
        logger.info("Moved FAQ content onto 'questions' on %d section(s).", restored)


async def rename_font_settings_to_their_variables(env):
    """Move a saved font choice onto the key its stylesheet actually reads.

    A theme setting's ``id`` IS the CSS variable it writes — id ``band`` emits
    ``--theme-band`` — but the two font settings were declared as ``heading`` and ``body``
    while every theme's CSS, and the shell's own defaults, read ``--theme-heading_font`` and
    ``--theme-body_font``. So picking a font downloaded the webfont and then set a variable
    no stylesheet read: the control looked like it worked and the page never changed.

    The ids now match the variables. A site that had already chosen a font has that choice
    stored under the old key, where nothing will ever look for it again, so it moves here.

    Idempotent and narrow: only the two keys, and only when the new one is not already set
    (a site that has since re-picked a font keeps what it re-picked).
    """
    Theme = env.model_cache.get("WebsiteTheme")
    if Theme is None:
        return
    renames = {"heading": "heading_font", "body": "body_font"}
    moved = 0
    for theme in await Theme.filter().all():
        data = theme.settings_data or {}
        if not any(old in data for old in renames):
            continue
        merged = dict(data)
        for old, new in renames.items():
            if old in merged:
                value = merged.pop(old)
                merged.setdefault(new, value)
        await theme.update(settings_data=merged)
        moved += 1
    if moved:
        logger.info("Moved saved font choices onto their variable names on %d theme(s).", moved)


async def backfill_inherited_section_defaults(env):
    """Give inheriting section templates the base's `default_settings`.

    Inheritance-on-omission covered `schema` but not `default_settings`, and a section is
    only half described by its schema: the base footer's Product / Company / Support columns
    live in the defaults. So a theme that shipped markup alone produced a section that was
    fully configurable and completely empty — a footer style named "Columns" with none.

    New installs are correct as soon as the inheritance covers both, because the fill happens
    on create. Databases installed before that keep a record with empty defaults forever,
    which is what this repairs.

    Narrow: only records already flagged `schema_inherited` (a theme that declares its own
    settings is untouched), only where the record has none and the base has some.
    """
    Template = env.model_cache.get("WebsiteSectionTemplate")
    Module = env.model_cache.get("Module")
    if Template is None or Module is None:
        return
    base_module = await Module.filter(identifier="website").first()
    if not base_module:
        return
    base_defaults = {
        record.identifier: record.default_settings
        for record in await Template.filter(source_module=base_module.id).all()
        if record.default_settings
    }
    if not base_defaults:
        return
    filled = 0
    for record in await Template.filter(schema_inherited=True).all():
        if record.default_settings or record.source_module_id == base_module.id:
            continue
        defaults = base_defaults.get(record.identifier)
        if not defaults:
            continue
        await Template.update([record], default_settings=defaults)
        filled += 1
    if filled:
        logger.info("Filled inherited default settings on %d section template(s).", filled)


async def resync_inherited_section_defaults(env):
    """Re-copy the base's default settings onto the records that inherited them.

    Inheritance fills a theme's omitted defaults once, when they are empty, so a correction
    to the base's own shipped content reaches new installs only — every existing site keeps
    the copy it took at install time. This carries one such correction: the base footer used
    our own brand name as the customer's placeholder company, so a fresh site's public footer
    read "Fullfinity" and "© Fullfinity" instead of a neutral placeholder.

    It also sets `defaults_inherited`, which did not exist when those copies were made: they
    are indistinguishable by inspection from a theme's deliberate content, so without the flag
    the sync cannot touch them and this would be needed again for every future correction.
    With it, this is the last entry of its kind.

    `schema_inherited` identifies the inheriting set exactly — a theme that declares its own
    schema also declares its own defaults — so this cannot overwrite deliberate content.
    """
    Template = env.model_cache.get("WebsiteSectionTemplate")
    Module = env.model_cache.get("Module")
    if Template is None or Module is None:
        return
    base_module = await Module.filter(identifier="website").first()
    if not base_module:
        return
    base_defaults = {
        record.identifier: record.default_settings
        for record in await Template.filter(source_module=base_module.id).all()
        if record.default_settings
    }
    resynced = 0
    for record in await Template.filter(schema_inherited=True).all():
        if record.source_module_id == base_module.id:
            continue
        defaults = base_defaults.get(record.identifier)
        if not defaults:
            continue
        if record.defaults_inherited and record.default_settings == defaults:
            continue
        await Template.update(
            [record], default_settings=defaults, defaults_inherited=True
        )
        resynced += 1
    if resynced:
        logger.info("Resynced inherited default settings on %d section template(s).", resynced)


# The themes that shipped a copy of the base's mega-menu settings. Named explicitly rather
# than detected, because "declares its own schema" is exactly what a legitimate third-party
# theme does — there is no property that separates our stale copy from someone's deliberate
# one, so the safe discriminator is knowing which modules we shipped it in.
_MEGA_MENU_COPYCATS = (
    "website_business_theme",
    "website_crisp_theme",
    "website_obsidian_theme",
)
_MEGA_MENU_IDENTIFIERS = ("mega_menu_columns", "mega_menu_cards")


async def adopt_base_mega_menu_settings(env):
    """Let three themes re-inherit the base's mega-menu schema and defaults.

    The mega menu's settings were never editable: the schema described only its heading, so
    the columns, their links and the featured panel were fixed at whatever shipped. Building
    the real schema (a nested repeater) in the base is only half the fix — three themes had
    copy-pasted the old two-field version, and a declared schema opts a record out of
    inheritance permanently. Left alone they would keep offering the heading alone forever,
    which is precisely the drift `schema_inherited` exists to prevent.

    Flipping the two flags is all that is needed, and it is deliberately all this does: the
    ledger replays BEFORE the data import, so the base's new values are not in the database
    yet and copying them here would copy the old ones. Setting the flags hands the record back
    to the inheritance machinery, which fills it from the base moments later — on the push
    when the base record is written, and again when the theme's own record is.

    Scoped to the modules we shipped the copy in, so a third-party theme that genuinely
    declares its own mega-menu settings is never touched.
    """
    Template = env.model_cache.get("WebsiteSectionTemplate")
    Module = env.model_cache.get("Module")
    if Template is None or Module is None:
        return
    modules = await Module.filter(identifier__in=list(_MEGA_MENU_COPYCATS)).all()
    if not modules:
        return
    adopted = 0
    for record in await Template.filter(
        identifier__in=list(_MEGA_MENU_IDENTIFIERS),
        source_module__in=[module.id for module in modules],
    ).all():
        if record.schema_inherited and record.defaults_inherited:
            continue
        await Template.update(
            [record], schema_inherited=True, defaults_inherited=True
        )
        adopted += 1
    if adopted:
        logger.info(
            "Handed %d mega-menu template(s) back to schema inheritance so their settings "
            "become editable.", adopted,
        )


#: The sections whose settings named a video by provider + id. Both are shipped by the base
#: module; a third-party section that borrowed the shape is not touched, because rewriting a
#: key belonging to somebody else's schema is not this migration's business.
_VIDEO_ID_SECTIONS = ("video_embed", "video_modal")


async def compose_video_links_from_type_and_id(env):
    """Turn `{video_type: youtube, video_id: abc}` into a single pasted-link setting.

    The editor used to ask which service the video was on and then for the video's ID — a
    value that appears nowhere on the page a merchant copies from — with a third field for
    "custom". One `video_url` replaced all three: the service and the id are read from the
    link. Sections already configured hold the old keys, so they are composed into the link
    the new field expects, or the video disappears from a page that was working.

    Reversing the two providers' canonical URL forms is exact, not a guess: an id is all
    either form carries. A `custom` section already stored its URL in `video_url` and is left
    alone. The old keys are dropped once the link is written — a setting no schema offers and
    no template reads is the dead weight this pass exists to remove.
    """
    Section = env.model_cache.get("WebPageLayout")
    if Section is None:
        return

    composed = 0
    for section in await Section.filter(template_identifier__in=list(_VIDEO_ID_SECTIONS)).all():
        settings = dict(section.settings_data or {})
        if not ({"video_type", "video_id"} & set(settings)):
            continue

        kind = (settings.pop("video_type", "") or "").strip().lower()
        video_id = (settings.pop("video_id", "") or "").strip()
        existing = (settings.get("video_url") or "").strip()

        if kind == "youtube" and video_id:
            settings["video_url"] = f"https://www.youtube.com/watch?v={video_id}"
        elif kind == "vimeo" and video_id:
            settings["video_url"] = f"https://vimeo.com/{video_id}"
        else:
            # `custom`, or a half-configured section: whatever URL it already held stands,
            # and an empty one stays empty rather than becoming a link to nothing.
            settings["video_url"] = existing

        await Section.update([section], settings_data=settings)
        composed += 1

    if composed:
        logger.info(
            "Composed %d video section(s) onto a single link setting (was provider + id).",
            composed,
        )


async def adopt_orphaned_website_content(env):
    """Give every site-less page and menu to the default site.

    `WebPage.website` and `WebsiteMenu.website` were optional, and the Pages form let the
    field be left blank, so a database can hold pages and menus that belong to no site. They
    are not merely untidy: the public catch-all resolves a site and filters by it, so such a
    page is reachable from nowhere — and the per-site slug uniqueness check is written as
    "if this page has a website", so several of them could claim `/about` between them with
    nothing objecting. Both models now refuse a blank on write; this is the same rule applied
    to the rows that predate it.

    SYSTEM pages (login, password reset) are excluded and stay site-less on purpose: they are
    shared by every site and rendered without one.

    Adopting them is the conservative repair. Deleting would destroy content someone wrote,
    and leaving them stranded keeps a page that cannot be opened, cannot be found, and blocks
    a slug on a site it does not belong to. Where a slug collision with the default site's
    own page would result, the orphan is left alone rather than renamed — its URL is the one
    thing about it we must not invent.
    """
    Website = env.model_cache.get("Website")
    WebPage = env.model_cache.get("WebPage")
    WebsiteMenu = env.model_cache.get("WebsiteMenu")
    if Website is None or WebPage is None or WebsiteMenu is None:
        return

    default_site = await Website.filter(is_default=True, active=True).first()
    if not default_site:
        default_site = await Website.filter(active=True).order_by("id ASC").first()
    if not default_site:
        return

    orphan_pages = await WebPage.filter(website__isnull=True, is_system=False).all()
    taken = set()
    if orphan_pages:
        existing = await WebPage.filter(website=default_site.id).all()
        taken = {(page.slug or "") for page in existing}

    adopted = 0
    for page in orphan_pages:
        slug = page.slug or ""
        if slug in taken:
            logger.warning(
                "Website migration: page %r (id %s) has no website and its URL '/%s' is "
                "already used on the default site, so it was left as-is. Assign it to a "
                "website by hand, or give it a different URL.",
                page.name, page.id, slug,
            )
            continue
        await page.update(website=default_site.id)
        taken.add(slug)
        adopted += 1

    orphan_menus = await WebsiteMenu.filter(website__isnull=True).all()
    for menu in orphan_menus:
        await menu.update(website=default_site.id)

    if adopted or orphan_menus:
        logger.info(
            "Website migration: adopted %d page(s) and %d menu(s) that belonged to no "
            "website onto '%s'.",
            adopted, len(orphan_menus), default_site.name,
        )
