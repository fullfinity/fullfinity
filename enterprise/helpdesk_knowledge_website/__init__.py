# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import get_model


async def _ensure_help_menu_items():
    """Add a 'Help' link (→ /help) to every website's navigation menu.

    Lives in this bridge (helpdesk_knowledge + website) rather than in
    helpdesk_knowledge itself, so the help center carries no website dependency.
    Idempotent: keyed on the /help URL so re-running install/update never
    duplicates it. Runs on both install and update so existing sites pick it up.

    `include_archived` is what makes that idempotency claim true. A menu item is
    archivable, so an ordinary filter returns only active rows — and an archived
    Help link therefore read as "no Help link here", so every update created
    another one. Two things followed: a site that had deliberately hidden Help
    got it back on the next upgrade, and the archived rows accumulated one per
    upgrade forever. An archived entry is still present; it has been switched
    off, which is a decision to respect rather than a gap to fill.
    """
    Website = get_model("Website")
    WebsiteMenu = get_model("WebsiteMenu")
    WebsiteMenuItem = get_model("WebsiteMenuItem")

    for website in await Website.filter(active__eq=True).all():
        for menu in await WebsiteMenu.filter(website__id__eq=website.id).all():
            existing = await (
                WebsiteMenuItem.filter(menu__id__eq=menu.id, url__eq="/help")
                .include_archived()
                .first()
            )
            if existing:
                continue
            last = (
                await WebsiteMenuItem.filter(menu__id__eq=menu.id, parent__isnull=True)
                .order_by("sequence DESC")
                .limit(1)
                .all()
            )
            max_sequence = last[0].sequence if last else 0
            await WebsiteMenuItem.create(
                menu=menu.id,
                label="Help",
                url="/help",
                sequence=max_sequence + 10,
            )


async def post_install():
    await _ensure_help_menu_items()


async def post_update():
    await _ensure_help_menu_items()
