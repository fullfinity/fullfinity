# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.modules.core.models._client_actions import app_reload


class WebsiteThemeExt(Model):
    """
    Website theme extension - adds website-specific functionality.

    The base WebsiteTheme model is defined in core module so it's always
    available for theme module discovery. This extension adds actions
    that require the website module to be installed.
    """

    __inherit__ = "WebsiteTheme"

    # Computed field for theme preview URL (renders actual website with this theme)
    preview_url = Char(url=True,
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
            if record.theme_module:
                # Use homepage with preview_theme query param
                record.preview_url = f"/?preview_theme={record.theme_module.identifier}"
            else:
                record.preview_url = ""

    @Model.calculate("theme_module")
    async def calculate_is_current_theme(self):
        """Which of these themes is live on some website — ONE query for the page."""
        records = [record for record in self]
        for record in records:
            record.is_current_theme = None
        ids = [record.id for record in records if record.id]
        if not ids:
            return

        in_use = {
            row["theme__id"]
            for row in await get_model("Website")
            .filter(theme__in=ids)
            .order_by()
            .annotate(sites=Count())
            .group_by("theme__id")
            .all()
            if row.get("sites")
        }
        for record in records:
            record.is_current_theme = "Current Theme" if record.id in in_use else None

    async def adopt_on_sites_without_one(cls, identifier: str):
        """Adopt the theme `identifier` — theme and default chrome — on every website that has
        no theme, and finish adopting it on sites already on it but missing its chrome.

        This is what a theme module's `post_install` (and `post_update`) calls. A site on a
        DIFFERENT theme is never touched: installing a theme must not take a site away from
        the one it uses. Idempotent — it fills what is missing and keeps a site's own chrome.
        The second state is why it belongs in `post_update` too: a site an older hook gave
        only the theme has already had its install.
        """
        theme = await cls.filter(identifier=identifier).first()
        if not theme:
            return
        Website = get_model("Website")
        unthemed = await Website.filter(theme__isnull=True).all()
        ours = await Website.filter(
            Q(theme__id=theme.id) & (Q(header_template__isnull=True) | Q(footer_template__isnull=True))
        ).all()
        for website in list(unthemed) + list(ours):
            await website.adopt_theme(theme)

    async def install_module(self):
        """Install the theme module."""
        await self.fetch_related("theme_module")
        if self.theme_module:
            name = self.theme_module.name
            await self.theme_module.immediate_install()
            # An install changes the views and menus this client is holding, so refetching
            # the theme list isn't enough — it has to boot again.
            return app_reload(t("{name} has been installed.", name=name))

    async def action_activate(self):
        """Activate theme on website. If only one website, apply directly. Otherwise show wizard."""
        Website = get_model("Website")
        websites = await Website.filter().all()

        if len(websites) == 1:
            # Only one website - activate directly
            website = websites[0]

            installed_module = await website._adopt_theme(self)

            notice = t("{theme} activated on {website}", theme=self.name, website=website.name)
            # Activating a theme that wasn't installed yet ran a module install, which
            # changes the views and menus this client is holding — refetching the theme
            # list isn't enough, the client has to boot again.
            if installed_module:
                return app_reload(notice)
            return {"type": "reload", "notify": notice}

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
            # Nothing happened — the theme could not even be resolved — so leave the
            # view exactly as it is rather than refetching it.
            return {
                "type": "notify",
                "message": "Theme module not found",
                "color": "red",
                "reload": False,
            }

        return {
            "type": "url",
            "url": f"/?preview_theme={self.theme_module.identifier}",
            "target": "_blank",
        }

    async def action_open_showcase(self):
        """Open theme showcase in new tab (shows all section templates with default settings)."""
        await self.fetch_related("theme_module")
        if not self.theme_module:
            # Nothing happened — the theme could not even be resolved — so leave the
            # view exactly as it is rather than refetching it.
            return {
                "type": "notify",
                "message": "Theme module not found",
                "color": "red",
                "reload": False,
            }

        return {
            "type": "url",
            "url": f"/website/theme-showcase/{self.theme_module.identifier}",
            "target": "_blank",
        }
