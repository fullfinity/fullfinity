# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
import hashlib


# Modern app-tile palette. Colors are assigned automatically by hashing the menu
# name (see get_deterministic_color) — no per-app configuration, it just works.
# Requirements this set is curated to meet, so any menu name lands on a good color:
#   - every slot is a UNIQUE hue (no name gets a doubled-up color across a screen)
#   - even walk around the wheel with consistent saturation/luminance (one system)
#   - deep enough that the white glyph on top stays legible (~3:1+ contrast)
MENU_COLORS = [
    "#5B6BB5",  # Indigo
    "#4C7EC0",  # Blue
    "#3E93BE",  # Sky
    "#3AA09E",  # Teal
    "#43A06E",  # Emerald
    "#56937B",  # Sage
    "#6BA052",  # Green
    "#8F8D42",  # Olive
    "#B5843F",  # Gold
    "#BE7145",  # Amber
    "#C4614F",  # Terracotta
    "#C0566E",  # Rose
    "#B85691",  # Pink
    "#A158AE",  # Orchid
    "#8560BE",  # Violet
    "#6E6AC0",  # Periwinkle
    "#6E7A94",  # Slate
    "#8A7B6E",  # Taupe
]


def get_deterministic_color(name: str) -> str:
    """
    Returns a consistent color for a given name.
    Same name always produces the same color.
    """
    if not name:
        return MENU_COLORS[0]
    # Use SHA256 with offset 12 for better distribution
    hash_bytes = hashlib.sha256(name.encode("utf-8")).digest()
    hash_int = int.from_bytes(hash_bytes[12:20], byteorder="big")
    return MENU_COLORS[hash_int % len(MENU_COLORS)]


class UiMenu(Model):
    _verbose_name = "Menu"
    _order_by = ["sequence ASC"]

    name = Char(max_length=255, required=True)
    parent = ManyToOne("UiMenu", related_name="child_menus", on_delete="CASCADE")
    icon = Char(
        max_length=255,
        description="Icon",
    )
    groups = ManyToMany("Group", related_name="menus", through="FkMenuGroup")
    action = ManyToOne("WindowAction", related_name="menus", on_delete="CASCADE")
    sequence = Integer(default=100)
    module = Char(max_length=255)

    @Model.validate("parent")
    async def check_parent_cycle(self):
        """A menu can't sit under itself or under one of its own submenus: the menu tree
        would loop, and every walk of it (the app launcher, breadcrumbs) with it."""
        await assert_no_parent_cycle(self)
    menu_color = Char(
        max_length=255,
        store=False,
        calculate="_compute_menu_color",
    )
    visible_setting = Char(
        max_length=512,
        description="Visible Setting",
        hint="Q-expression to control visibility based on config values (e.g., 'Q(use_variants__eq=True)')",
    )
    developer = Boolean(
        default=False,
        description="Developer Only",
        hint="Only shown to admins when developer mode is enabled in the browser.",
    )
    category = Selection(
        choices=["Productivity", "Commercial", "Marketing", "Operations", "Tools", "Admin"],
        max_length=50,
        description="App Category",
        hint="Category for grouping in app launcher (root menus only)",
    )

    @Model.calculate("name")
    async def _compute_menu_color(self):
        """Compute menu color deterministically based on menu name."""
        for record in self:
            record.menu_color = get_deterministic_color(record.name)

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.ormcache import menu_cache
        from fullfinity.engine.reference_surfaces import check_references_on_save

        await check_references_on_save(result)
        menu_cache.invalidate()
        # ...and the browsers, which hold the composed nav menu keyed by the UI-metadata
        # version and serve it with no request while that version holds.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.ormcache import menu_cache
        from fullfinity.engine.reference_surfaces import check_references_on_save

        await check_references_on_save(records, only_fields=set(vals))
        menu_cache.invalidate()
        # ...and the browsers, which hold the composed nav menu keyed by the UI-metadata
        # version and serve it with no request while that version holds.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result

    async def delete(cls, records):
        result = await super().delete(records)
        from fullfinity.engine.ormcache import menu_cache

        menu_cache.invalidate()
        # ...and the browsers, which hold the composed nav menu keyed by the UI-metadata
        # version and serve it with no request while that version holds.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result


class FkMenuGroup(Model):
    ui_menu = ManyToOne("UiMenu", related_name="menu_groups", on_delete="CASCADE")
    group = ManyToOne("Group", related_name="group_menus", on_delete="CASCADE")

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.ormcache import menu_cache

        menu_cache.invalidate()
        # ...and the browsers, which hold the composed nav menu keyed by the UI-metadata
        # version and serve it with no request while that version holds.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.ormcache import menu_cache

        menu_cache.invalidate()
        # ...and the browsers, which hold the composed nav menu keyed by the UI-metadata
        # version and serve it with no request while that version holds.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result

    async def delete(cls, records):
        result = await super().delete(records)
        from fullfinity.engine.ormcache import menu_cache

        menu_cache.invalidate()
        # ...and the browsers, which hold the composed nav menu keyed by the UI-metadata
        # version and serve it with no request while that version holds.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result
