from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class Website(Model):
    """
    Website model - represents a single website within a company.
    Each company can have multiple websites, each with its own theme,
    pages, menus, and settings.
    """

    _verbose_name = "Website"
    _track = True
    _order_by = ["name ASC"]

    active = Boolean(default=True, description="Active")
    name = Char(
        max_length=255,
        required=True,
        description="Website Name",
    )

    code = Char(
        max_length=100,
        description="Website Code",
        index=True,
        hint="Used for ?website= query param in dev/preview mode",
    )

    company = ManyToOne(
        "Company",
        related_name="websites",
        on_delete="CASCADE",
        description="Company",
        default=lambda self: env_ctx.get().default_company_id,
    )

    # Domain/URL settings
    domain = Char(
        max_length=255,
        description="Primary Domain",
        hint="e.g., www.example.com",
    )

    # Active theme for this website
    theme = ManyToOne(
        "WebsiteTheme",
        related_name="websites",
        on_delete="SET NULL",
        description="Active Theme",
    )

    # Homepage
    homepage = ManyToOne(
        "WebPage",
        related_name="homepage_for_websites",
        on_delete="SET NULL",
        description="Homepage",
    )

    # Default menu for navigation
    default_menu = ManyToOne(
        "WebsiteMenu",
        related_name="default_for_websites",
        on_delete="SET NULL",
        description="Main Navigation Menu",
    )

    # Global footer template (rendered on all pages including system pages)
    footer_template = ManyToOne(
        "WebsiteSectionTemplate",
        related_name="footer_for_websites",
        on_delete="SET NULL",
        description="Footer Template",
        hint="Displayed on all pages including login, signup, etc.",
    )

    # SEO defaults
    default_meta_title = Char(
        max_length=255,
        description="Default Meta Title",
    )
    default_meta_description = Text(
        description="Default Meta Description",
    )

    # Branding
    logo = File(
        description="Logo",
    )
    favicon = File(
        description="Favicon",
    )

    # Social links
    social_links = JSON(
        description="Social Media Links",
        default={},
        hint='e.g., {"facebook": "https://...", "twitter": "https://..."}',
    )

    # Footer settings (managed via page builder)
    footer_settings = JSON(
        description="Footer Settings",
        default={},
        hint="Company name, description, link columns, legal links, etc.",
    )

    # Analytics
    google_analytics_id = Char(
        max_length=50,
        description="Google Analytics ID",
    )

    is_default = Boolean(
        description="Default website for this company",
        default=False,
    )

    # Computed field for the website preview URL (renders home page as image)
    preview_url = Char(
        max_length=500,
        calculate="calculate_preview_url",
        store=False,
        description="Preview URL",
    )

    # Computed field for theme name display
    theme_name = Char(
        max_length=255,
        calculate="calculate_theme_name",
        store=False,
        description="Theme Name",
    )

    # Related fields from theme for display
    theme_icon = Char(
        max_length=50,
        related_field="theme__theme_icon",
        store=False,
        description="Theme Icon",
    )
    theme_color = Char(
        max_length=50,
        related_field="theme__theme_color",
        store=False,
        description="Theme Color",
    )

    async def capture_contact_lead(cls, fields, settings):
        """Hook: turn a website contact-form submission into a CRM lead.

        Base website has no CRM dependency, so this is a no-op. The `website_crm`
        bridge overrides it to create a CrmLead. Called by the contact controller
        after the notification email, so capture is additive (email still sent).
        `fields` is the submitted {field_id: value} dict.
        """
        return None

    async def calculate_preview_url(self):
        """Calculate the preview URL for the website homepage."""
        # Build the URL to the website homepage
        # Use the code if available, otherwise use a direct path
        if self.code:
            self.preview_url = f"/?website={self.code}"
        elif self.domain:
            self.preview_url = f"https://{self.domain}/"
        else:
            self.preview_url = "/"

    async def calculate_theme_name(self):
        """Calculate the theme name for display."""
        if self.theme:
            await self.fetch_related("theme")
            if self.theme:
                self.theme_name = self.theme.name
            else:
                self.theme_name = ""
        else:
            self.theme_name = "No theme"

    async def action_open_builder(self):
        """Open the website builder for the homepage of this website."""
        # Get the homepage for this website
        homepage_id = None
        if self.homepage:
            await self.fetch_related("homepage")
            homepage_id = self.homepage if isinstance(self.homepage, int) else self.homepage.id
        else:
            # Fall back to finding the homepage (empty slug) for this website
            WebPage = get_model("WebPage")
            homepage = await WebPage.filter(
                website__id__eq=self.id,
                slug__eq="",
            ).first()
            if homepage:
                homepage_id = homepage.id

        if not homepage_id:
            # No homepage found, try to get any page for this website
            WebPage = get_model("WebPage")
            any_page = await WebPage.filter(website__id__eq=self.id).first()
            if any_page:
                homepage_id = any_page.id

        if not homepage_id:
            from fullfinity.engine.base import UserError

            raise UserError("No pages found for this website. Create a page first.")

        return {
            "type": "url",
            "url": f"/app/website/page-builder/{homepage_id}",
            "target": "self",
        }

    async def action_switch_theme(self, theme_id: int):
        """Switch this website to a new theme.

        This will:
        1. Install the theme module if not already installed
        2. Set the new theme on this website

        Note: Page layouts (sections) are preserved. They reference templates
        by identifier, and the new theme's templates will be used at render time.
        User content in settings_data is kept intact.
        """
        from fullfinity.engine.base import UserError

        WebsiteTheme = get_model("WebsiteTheme")
        theme = await WebsiteTheme.filter(id=theme_id).first()
        if not theme:
            raise UserError("Theme not found.")

        # 1. Install theme module if not installed
        await theme.fetch_related("theme_module")
        if theme.theme_module and theme.theme_module.state != "Installed":
            await theme.theme_module.immediate_install()

        # 2. Set the new theme on this website
        # Layouts are preserved - they reference templates by identifier,
        # and the new theme's templates will override at render time
        self.theme = theme_id
        await self.save()

    async def action_go_to_website(self):
        """Open the website in a new browser tab."""
        # Build the URL based on available info
        if self.code:
            url = f"/?website={self.code}"
        elif self.domain:
            url = f"https://{self.domain}/"
        else:
            url = "/"

        return {
            "type": "url",
            "url": url,
            "target": "_blank",
        }

    async def action_change_theme(self):
        """Open theme selector for this website."""
        from fullfinity.engine.core.models.action_builder import get_action

        return await get_action(
            identifier="theme_action",
            ctx={
                "website_id": self.id,
                "select_mode": True,
            },
        )

    async def action_translate_all_pages(self):
        """
        Translate all page content across this website to active languages using AI.
        Extracts text values from all sections' settings_data and the website's
        footer_settings, then stores translations in the Translation model.
        """
        from fullfinity.engine.translation import translate_strings_with_ai

        Language = get_model("Language")
        languages = await Language.filter(active=True).exclude(code="en").all()

        if not languages:
            raise UserError("No active languages found to translate to. Add languages in Settings > Languages.")

        lang_names = {
            "es": "Spanish",
            "fr": "French",
            "de": "German",
            "pt-BR": "Portuguese (Brazilian)",
            "zh-CN": "Chinese (Simplified)",
            "ja": "Japanese",
            "ar": "Arabic",
            "it": "Italian",
            "nl": "Dutch",
            "ru": "Russian",
            "ko": "Korean",
        }

        # Get all pages for this website
        WebPage = get_model("WebPage")
        pages = await WebPage.filter(website__id__eq=self.id).prefetch_related("page_blocks").all()

        if not pages:
            raise UserError("No pages found for this website.")

        # Extract all text values from settings_data across all pages
        strings_to_translate = {}

        def extract_text_values(obj):
            """Recursively extract string values from settings_data."""
            if isinstance(obj, str):
                text = obj.strip()
                if len(text) >= 2 and any(c.isalpha() for c in text):
                    if not text.startswith(("http", "#", ".", "rgb", "var(", "/")):
                        strings_to_translate[text] = text
            elif isinstance(obj, dict):
                for value in obj.values():
                    extract_text_values(value)
            elif isinstance(obj, list):
                for item in obj:
                    extract_text_values(item)

        for page in pages:
            for section in page.page_blocks or []:
                if section.settings_data:
                    extract_text_values(section.settings_data)

        # Extract from website footer_settings
        if self.footer_settings:
            extract_text_values(self.footer_settings)

        # Extract menu item labels and mega menu settings
        await self.fetch_related("default_menu")
        if self.default_menu:
            MenuItem = get_model("WebsiteMenuItem")
            menu_items = await MenuItem.filter(menu__id__eq=self.default_menu.id).all()
            for item in menu_items:
                if item.label:
                    text = item.label.strip()
                    if len(text) >= 2:
                        strings_to_translate[text] = text
                if item.mega_menu_settings:
                    extract_text_values(item.mega_menu_settings)

        if not strings_to_translate:
            raise UserError("No translatable text found in pages, menus, or footer.")

        # Translate and store for each language
        Translation = get_model("Translation")
        total_created = 0

        for language in languages:
            lang_code = language.code
            lang_name = lang_names.get(lang_code, lang_code)

            existing = await Translation.filter(
                language=language.id, source__in=list(strings_to_translate.keys())
            ).all()
            existing_sources = {t.source for t in existing if t.value}

            new_strings = {k: v for k, v in strings_to_translate.items() if k not in existing_sources}

            if not new_strings:
                continue

            translated = await translate_strings_with_ai(new_strings, lang_code, lang_name)

            for source, value in translated.items():
                if value and value != source:
                    await Translation.create(
                        language=language.id,
                        key=source[:255],
                        source=source,
                        value=value,
                        module="website",
                    )
                    total_created += 1

        return {
            "type": "notification",
            "message": f"Translated {len(strings_to_translate)} strings across {len(pages)} pages to {len(languages)} languages. Created {total_created} new translations.",
        }

    async def store_preview_draft(cls, draft_settings: dict) -> dict:
        """
        Store draft settings for preview and return a token.

        This allows POST-based preview instead of encoding large draft data
        in URL parameters. The token can be used in the preview URL:
        /?preview=1&preview_token=<token>

        Args:
            draft_settings: Dictionary containing section settings, _newSections,
                           _deletedSections, _theme, _footer, etc.

        Returns:
            {"token": "<uuid>"}
        """
        import uuid
        from fullfinity.engine.cache import CacheManager

        # Generate a unique token
        token = str(uuid.uuid4())

        # Store in cache with 10 minute TTL (plenty for preview editing)
        cache = CacheManager()
        await cache.update(
            cache_name="preview_draft",
            key=token,
            value=draft_settings,
            ttl=600,  # 10 minutes
        )

        return {"token": token}

    async def get_preview_draft(cls, token: str) -> dict:
        """
        Retrieve draft settings from cache using a preview token.

        Args:
            token: The preview token returned by store_preview_draft

        Returns:
            The draft settings dict, or None if not found/expired
        """
        from fullfinity.engine.cache import CacheManager

        cache = CacheManager()
        return await cache.get(cache_name="preview_draft", key=token)
