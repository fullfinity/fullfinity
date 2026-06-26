from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ThemeActivateWizard(Model):
    """
    Transient wizard for activating a theme on a specific website.
    Shows a list of websites as RadioCards for selection.
    """

    _transient = True
    _verbose_name = "Activate Theme"

    theme = ManyToOne(
        "WebsiteTheme",
        related_name="activate_wizards",
        required=True,
        on_delete="CASCADE",
        description="Theme to Activate",
    )

    website = ManyToOne(
        "Website",
        related_name="theme_activate_wizards",
        required=True,
        on_delete="CASCADE",
        description="Website",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Populate defaults from context."""
        defaults = await super()._default_get(context)

        if not context:
            return defaults

        theme_id = context.get("default_theme")
        if theme_id:
            defaults["theme"] = theme_id

        return defaults

    async def action_confirm(self):
        """Activate the theme on the selected website."""

        if not self.theme:
            raise UserError("Theme must be selected.")

        if not self.website:
            raise UserError("Website must be selected.")

        # Get the website - could be an object or an ID
        if isinstance(self.website, int):
            Website = get_model("Website")
            website = await Website.filter(id=self.website).first()
            if not website:
                raise UserError("Website not found.")
        else:
            website = self.website
        website_id = website.id
        # Get the theme
        if isinstance(self.theme, int):
            WebsiteTheme = get_model("WebsiteTheme")
            theme = await WebsiteTheme.filter(id=self.theme).first()
            if not theme:
                raise UserError("Theme not found.")
        else:
            theme = self.theme

        # Install the theme module if not already installed
        await theme.fetch_related("theme_module")
        if theme.theme_module and theme.theme_module.state != "Installed":
            await theme.theme_module.immediate_install()
        Website = get_model("Website")
        website = await Website.filter(id=website_id).first()
        # Switch the theme on the website
        website.theme = theme
        await website.save()
        return {
            "type": "close",
            "reload": True,
            "notify": f"{theme.name} activated on {website.name}",
        }
