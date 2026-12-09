# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WebsiteMenu(Model):
    _verbose_name = "Website Menu"

    name = Char(
        max_length=255,
        description="Menu Name",
        required=True,
    )
    identifier = Char(
        max_length=100,
        description="Unique Identifier",
        required=True,
        index=True,
    )

    # Website this menu belongs to
    website = ManyToOne(
        "Website",
        related_name="menus",
        on_delete="CASCADE",
        description="Website",
    )

    @Model.validate("website")
    async def validate_website(self):
        """A menu with no site is navigation nothing can render.

        Checked here rather than declared `required=True` on the column so that databases
        carrying an existing site-less menu keep loading; those rows are adopted by the
        default site in `migrations.adopt_orphaned_website_content`.
        """
        if self.website_id:
            return
        raise ValidationError(t("Choose which website this menu belongs to."))


class WebsiteMenuItem(Model):
    _verbose_name = "Website Menu Item"
    _name_field = "label"

    active = Boolean(default=True, description="Active")
    menu = ManyToOne(
        "WebsiteMenu",
        related_name="items",
        on_delete="CASCADE",
        description="Parent Menu",
        required=True,
    )
    parent = ManyToOne(
        "WebsiteMenuItem",
        related_name="children",
        on_delete="CASCADE",
        description="Parent Item (for nested menus)",
    )

    label = Char(
        max_length=255,
        description="Display Label",
        required=True,
    )
    url = Char(
        max_length=500,
        description="URL (external link)",
    )
    page = ManyToOne(
        "WebPage",
        related_name="menu_items",
        on_delete="SET NULL",
        description="Internal Page Link",
    )

    sequence = Integer(
        description="Display Order",
        default=10,
    )
    open_in_new_tab = Boolean(
        description="Open link in new tab",
        default=False,
    )

    # Icon for menu item (Bootstrap Icons)
    icon = Char(
        max_length=100,
        description="Bootstrap Icon (e.g., 'bi-house')",
    )

    # Mega menu: reference a section template for rich dropdown content
    # When set, clicking this item shows the section as a mega menu dropdown
    # This allows full creative control using the section template system
    mega_menu_section = ManyToOne(
        "WebsiteSectionTemplate",
        related_name="menu_items",
        on_delete="SET NULL",
        description="Mega Menu Section (uses section template for dropdown content)",
    )

    # Settings data for the mega menu section (same as page sections)
    mega_menu_settings = JSON(
        description="Settings for the mega menu section",
        default=lambda self: {},
    )

    async def create(cls, records):
        """A mega menu chosen for an item starts from its sample text — see `update`."""
        for vals in records:
            await cls._take_mega_menu_sample_text(vals, vals.get("mega_menu_section"), vals.get("menu"))
        return await super().create(records)

    async def update(cls, records, **vals):
        """The item stores its mega menu's sample text for every setting it was not given.

        Sample text is copied onto the item when the mega menu is chosen and owned by it from
        then on; a render never reads it (see `merge_section_settings`), so a theme switch or
        a theme update cannot change what the dropdown says."""
        from_file = any(record.ctx.get("from_data_file") for record in records or [])
        chosen = "mega_menu_section" in vals
        if not chosen and not (from_file and "mega_menu_settings" in vals):
            # Settings written on their own (the builder, an upgrade step) are stored as given.
            return await super().update(records, **vals)
        updated = []
        for record in records:
            own = dict(vals)
            own.setdefault("mega_menu_settings", record.mega_menu_settings)
            await cls._take_mega_menu_sample_text(
                own, own.get("mega_menu_section", record.mega_menu_section_id), record.menu_id
            )
            updated.extend(await super().update([record], **own))
        return RecordList(updated)

    async def _take_mega_menu_sample_text(cls, vals, section, menu):
        from fullfinity.modules.website._section_settings import (
            drawn_template, sample_settings, site_theme_module_id,
        )

        section_id = section.id if isinstance(section, Model) else section
        if not section_id:
            return
        menu_id = menu.id if isinstance(menu, Model) else menu
        with elevate():
            chosen = await get_model("WebsiteSectionTemplate").filter(id=section_id).first()
            if chosen is None:
                return
            site_id = None
            if menu_id:
                menu_record = await get_model("WebsiteMenu").filter(id=menu_id).first()
                site_id = menu_record.website_id if menu_record else None
            drawn = await drawn_template(chosen.identifier, await site_theme_module_id(site_id))
        settings = sample_settings(drawn or chosen)
        settings.update(vals.get("mega_menu_settings") or {})
        vals["mega_menu_settings"] = settings
