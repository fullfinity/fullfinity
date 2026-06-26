from fullfinity.engine.base import *


class WebsiteThemeExt(Model):
    """
    Website theme extension - adds website-specific functionality.

    The base WebsiteTheme model is defined in core module so it's always
    available for theme module discovery. This extension adds actions
    that require the website module to be installed.
    """

    __inherit__ = "WebsiteTheme"

    # Computed field for theme preview URL (renders actual website with this theme)
    preview_url = Char(
        max_length=500,
        calculate="calculate_preview_url",
        store=False,
        description="Preview URL",
    )

    # Computed field to check if this theme is currently active on any website
    is_current_theme = Char(
        calculate="calculate_is_current_theme",
        store=False,
        description="Is Current Theme",
    )

    @Model.calculate("theme_module")
    async def calculate_preview_url(self):
        """Calculate the preview URL for the theme (shows user's website with this theme)."""
        for record in self:
            await record.fetch_related("theme_module")
            if record.theme_module:
                # Use homepage with preview_theme query param
                record.preview_url = f"/?preview_theme={record.theme_module.identifier}"
            else:
                record.preview_url = ""

    @Model.calculate("theme_module")
    async def calculate_is_current_theme(self):
        """Check if this theme is currently active on any website."""
        for record in self:
            Website = get_model("Website")
            website = await Website.filter(theme__id__eq=record.id).first()
            record.is_current_theme = "Current Theme" if website is not None else None

    async def install_module(self):
        """Install the theme module."""
        await self.fetch_related("theme_module")
        if self.theme_module:
            await self.theme_module.immediate_install()

    async def action_activate(self):
        """Activate theme on website. If only one website, apply directly. Otherwise show wizard."""
        Website = get_model("Website")
        websites = await Website.filter().all()

        if len(websites) == 1:
            # Only one website - activate directly
            website = websites[0]

            # Install theme module if not already installed
            await self.fetch_related("theme_module")
            if self.theme_module and self.theme_module.state != "Installed":
                await self.theme_module.immediate_install()

            # Refetch website after module operations
            website = await Website.filter(id=website.id).first()
            website.theme = self.id
            await website.save()

            return {
                "type": "reload",
                "notify": f"{self.name} activated on {website.name}",
            }

        # Multiple websites - show wizard
        return {
            "type": "wizard",
            "model": "ThemeActivateWizard",
            "view": "theme_activate_wizard_view",
            "title": "Activate Theme",
            "ctx": {
                "default_theme": self.id,
            },
        }

    async def action_preview(self):
        """Open theme preview in new tab (shows user's website with this theme)."""
        await self.fetch_related("theme_module")
        if not self.theme_module:
            return {"type": "notify", "message": "Theme module not found", "color": "red"}

        return {
            "type": "url",
            "url": f"/?preview_theme={self.theme_module.identifier}",
            "target": "_blank",
        }

    async def action_open_showcase(self):
        """Open theme showcase in new tab (shows all section templates with default settings)."""
        await self.fetch_related("theme_module")
        if not self.theme_module:
            return {"type": "notify", "message": "Theme module not found", "color": "red"}

        return {
            "type": "url",
            "url": f"/website/theme-showcase/{self.theme_module.identifier}",
            "target": "_blank",
        }
