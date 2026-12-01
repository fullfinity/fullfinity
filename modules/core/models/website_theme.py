# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WebsiteTheme(Model):
    """
    Website theme - provides styling (CSS/JS) on top of Bootstrap 5.

    This base model is defined in core so it's always available for theme
    module discovery. The website module extends this with additional
    functionality (views, actions, security).

    A theme supplies:
    - CSS files for colors, fonts, component styling
    - JS files for additional behaviors
    - CSS variables (see the ROLE CONTRACT below) for customization
    - Presets for predefined color schemes
    - Its own section templates: each shipped theme carries its own markup for all ~30
      section types, and those differ substantially between themes (29 of 30 are
      materially different between two shipped themes) — a theme is not a palette swap.

    This docstring used to claim "themes do NOT own sections — sections are independent
    and use Bootstrap 5 classes; themes just style those classes." That stopped being
    true: the section templates moved into the themes. Shared, behaviour-bearing chrome
    (the page header and footer) is the exception and stays centrally defined, because
    duplicating it per theme is how implementations drift apart.

    ROLE CONTRACT — the structural variables a CONSUMER may rely on, and their direction:

        background  the page ground
        surface     a RAISED card; never darker than `background`, in either mode
        band        a tinted strip INSIDE a surface (table headers, alternating sections)

    `surface` meaning "raised card" is load-bearing: the customer portal maps its styling
    onto these roles 1:1 and derives nothing of its own, so a theme that ships the pair
    inverted renders every card as if pressed into the page. Themes that used `surface`
    for a section tint must move that value to `band`.

    Roles are declared in `css_variables` by BARE NAME (`background`, not
    `--theme-background`); the prefix is added at render. Only non-role custom properties
    (Bootstrap's `--bs-*`) keep a prefix. Enforced by core's test_theme_contract.
    """

    _verbose_name = "Website Theme"

    name = Char(
        max_length=255,
        description="Theme Name",
        required=True,
    )
    identifier = Char(
        # 255, the engine's width: a declared 100 never took effect (website extends this
        # model and composition kept the engine's copy), so the live column is 255.
        max_length=255,
        description="Unique Identifier",
        required=True,
        index=True,
        unique=True,
    )
    description = Text(
        description="Theme Description",
    )
    thumbnail = File(
        description="Preview Image",
    )

    # Link to theme module (for installation tracking)
    theme_module = ManyToOne(
        "Module",
        related_name="themes",
        description="Theme Module",
        on_delete="CASCADE",
    )

    # Computed state based on module installation status
    state = Selection(
        choices=["Not Installed", "Installed"],
        default="Not Installed",
        max_length=50,
        calculate="get_state",
        store=False,
    )

    # Asset paths (relative to theme module's static/ directory)
    css_files = JSON(
        description="CSS files to load (e.g. ['css/theme.css'])",
        default=[],
    )
    js_files = JSON(
        description="JS files to load (e.g. ['js/theme.js'])",
        default=[],
    )

    # CSS variables for customization (Bootstrap 5 compatible)
    css_variables = JSON(
        description="CSS variables to set (e.g. {'--bs-primary': '#1a1a1a'})",
        default={},
    )

    # Theme settings schema (what users can customize in the UI)
    settings_schema = JSON(
        description="Schema defining customizable settings",
        default=[],
    )
    # User's customized values
    settings_data = JSON(
        description="User's customized setting values",
        default={},
    )

    # Theme presets (predefined color/style combinations)
    presets = JSON(
        description="Predefined style presets",
        default=[],
    )

    # The chrome this theme is designed around, by section-template IDENTIFIER rather than
    # by record: every theme ships its own copy of an identifier, and the renderer already
    # resolves identifier -> the active theme's copy, then the base one. Naming a record here
    # would pin one theme's private copy and dangle the moment the site switched theme.
    #
    # Applied when the theme is activated on a site. Switching theme is a request for that
    # theme's look, so it replaces the site's current header/footer choice — the site can
    # pick something else afterwards in the builder.
    default_header = Char(
        max_length=100,
        description="Default Header",
        hint="Section template identifier, e.g. header_classic. Applied when this theme is activated.",
    )
    default_footer = Char(
        max_length=100,
        description="Default Footer",
        hint="Section template identifier, e.g. footer_mega. Applied when this theme is activated.",
    )

    # Whether the theme supports light/dark mode toggle
    supports_dark_mode = Boolean(
        description="Supports Dark Mode",
        default=False,
        hint="If enabled, shows a light/dark mode toggle in the navigation",
    )

    # Related fields from theme_module for display
    theme_icon = Char(
        max_length=50,
        related_field="theme_module__icon",
        store=False,
        description="Theme Icon",
    )
    theme_color = Char(
        max_length=50,
        related_field="theme_module__color",
        store=False,
        description="Theme Color",
    )
    theme_description = Text(
        related_field="theme_module__description",
        store=False,
        description="Theme Description",
    )

    async def get_state(self):
        """Calculate state based on module installation status."""
        for record in self:
            record.state = "Not Installed"
            await record.fetch_related("theme_module")
            if record.theme_module and record.theme_module.state == "Installed":
                record.state = "Installed"

    def get_css_variable_style(self) -> str:
        """Generate inline CSS for custom variables."""
        if not self.css_variables:
            return ""
        vars_css = "; ".join(f"{k}: {v}" for k, v in self.css_variables.items())
        return f":root {{ {vars_css} }}"

    def schema_defaults(self) -> dict:
        """Every `default:` declared in `settings_schema`, as a flat {id: value} map.

        A theme declares its typeface, radius and colours as setting defaults, but until
        this existed nothing materialised them: the rendered variables were built from
        `css_variables` and `settings_data` only, and `settings_data` holds what a user has
        SAVED. So a theme nobody had opened the settings form for contributed none of its
        declared defaults — which is why all three shipped themes asked for a webfont and
        every one of them rendered in the system fallback.
        """
        defaults = {}
        for group in self.settings_schema or []:
            for setting in (group or {}).get("settings", []) or []:
                key = (setting or {}).get("id")
                if key and setting.get("default") is not None:
                    defaults[key] = setting["default"]
        return defaults

    def resolve_variables(self, draft: dict | None = None) -> dict:
        """The theme's final variable map — the ONE place this is assembled.

        Lowest to highest precedence: declared setting defaults, the theme's
        `css_variables`, then the settings a user has chosen. Every surface that renders a
        theme (website pages, the portal, section previews) must call this rather than
        merging the pieces itself; three call sites each doing their own merge is how they
        came to disagree about what a theme is.

        A `draft` REPLACES `settings_data` rather than overlaying it, because that is what
        it is: the builder's settings panel holds the whole map, and Save writes it to
        `settings_data` whole. Overlaying made a draft unable to express the removal of a
        setting — so picking a palette preset that clears them (the theme's default preset,
        whose `settings` are `{}`) left the preview on the saved palette, and the choice
        only appeared once it had been saved. Hence `is not None`: an EMPTY draft is a real
        draft meaning "no overrides, render the theme's declared defaults", not "no draft".
        """
        settings = (self.settings_data or {}) if draft is None else draft
        return {
            **self.schema_defaults(),
            **(self.css_variables or {}),
            **settings,
        }
