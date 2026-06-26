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


class WebsiteMenuItem(Model):
    _verbose_name = "Website Menu Item"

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
