from fullfinity.engine.base import *


class WebPageWebsite(Model):
    """Extends WebPage with website scope and SEO fields."""

    __inherit__ = "WebPage"

    # Website this page belongs to
    website = ManyToOne(
        "Website",
        related_name="pages",
        on_delete="CASCADE",
        description="Website",
    )

    # === SEO ===
    # The page renderer already reads meta_title / meta_description / og_image;
    # these declarations complete the feature (and fix the latent AttributeError
    # when the renderer touched them on a real page).
    meta_title = Char(
        max_length=255,
        description="Meta Title",
        hint="Title tag / OG title. Falls back to the page name when empty.",
    )
    meta_description = Text(
        description="Meta Description",
        hint="Search-result and social-share description (~155 chars).",
    )
    meta_keywords = Char(
        max_length=255,
        description="Meta Keywords",
        hint="Comma-separated keywords (legacy; minor SEO value).",
    )
    og_image = Char(
        max_length=500,
        description="Social Image URL",
        hint="Image shown when the page is shared (Open Graph / Twitter card).",
    )
    canonical_url = Char(
        max_length=500,
        description="Canonical URL",
        hint="Preferred URL for this page, to avoid duplicate-content penalties.",
    )
    seo_noindex = Boolean(
        default=False,
        description="No Index",
        hint="Ask search engines not to index this page (robots noindex).",
    )

    async def action_open_page_builder(self):
        """Open the page builder for this page."""
        return {
            "type": "url",
            "url": f"/app/website/page-builder/{self.id}",
            "target": "self",
        }

    async def action_translate_content(self):
        """
        Translate all section content to active languages using AI.
        Extracts text values from settings_data and stores translations
        in the Translation model for auto_translate to use at render time.
        """
        from fullfinity.engine.translation import translate_strings_with_ai

        # Get all active languages (excluding English)
        Language = get_model("Language")
        languages = await Language.filter(active=True).exclude(code="en").all()

        if not languages:
            raise UserError("No active languages found to translate to. Add languages in Settings > Languages.")

        # Language names for AI prompts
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

        # Get all sections for this page
        await self.fetch_related("page_blocks")
        sections = self.page_blocks or []

        if not sections:
            raise UserError("No sections found on this page to translate.")

        # Extract all text values from settings_data
        strings_to_translate = {}

        def extract_text_values(obj, prefix=""):
            """Recursively extract string values from settings_data."""
            if isinstance(obj, str):
                # Only translate non-empty strings that look like content
                text = obj.strip()
                if len(text) >= 2 and any(c.isalpha() for c in text):
                    # Skip URLs, CSS classes, color codes, etc.
                    if not text.startswith(("http", "#", ".", "rgb", "var(", "/")):
                        strings_to_translate[text] = text
            elif isinstance(obj, dict):
                for key, value in obj.items():
                    extract_text_values(value, f"{prefix}.{key}")
            elif isinstance(obj, list):
                for item in obj:
                    extract_text_values(item, prefix)

        for section in sections:
            if section.settings_data:
                extract_text_values(section.settings_data)

        if not strings_to_translate:
            raise UserError("No translatable text found in section settings.")

        # Translate and store for each language
        Translation = get_model("Translation")
        total_created = 0

        for language in languages:
            lang_code = language.code
            lang_name = lang_names.get(lang_code, lang_code)

            # Check which strings already have translations
            existing = await Translation.filter(
                language=language.id, source__in=list(strings_to_translate.keys())
            ).all()
            existing_sources = {t.source for t in existing if t.value}

            # Filter to only new strings
            new_strings = {k: v for k, v in strings_to_translate.items() if k not in existing_sources}

            if not new_strings:
                continue

            # Translate with AI
            translated = await translate_strings_with_ai(new_strings, lang_code, lang_name)

            # Store translations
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
            "message": f"Translated {len(strings_to_translate)} strings to {len(languages)} languages. Created {total_created} new translations.",
        }

    # SEO fields
    meta_title = Char(
        max_length=255,
        description="Meta Title (for search engines)",
    )
    meta_description = Text(
        description="Meta Description (for search engines)",
    )
    og_image = Char(
        max_length=500,
        description="Open Graph Image URL",
    )

    # Publishing
    published = Boolean(
        description="Page is published and visible",
        default=False,
    )
    publish_date = Datetime(
        description="Date when page was published",
    )


class WebsitePageSection(Model):
    """
    A section instance on a page.

    Uses render-time template lookup instead of copying template content.
    This architecture provides:
    - Theme switches work instantly without data loss
    - Template bug fixes apply immediately to all pages
    - Themes can override base templates by providing same identifier
    - User content (settings_data) is completely theme-independent

    The template_identifier links to WebsiteSectionTemplate at render time.
    Template resolution order:
    1. Theme's template (if website has theme with matching identifier)
    2. Base WebsiteSectionTemplate (from website module)
    """

    __inherit__ = "WebPageLayout"
    _verbose_name = "Page Section"
    _order_by = ["order ASC"]

    # The section's display name (copied from template or user-defined)
    name = Char(
        max_length=255,
        description="Section Name",
    )

    # Reference to template - looked up at render time
    # This is the key field that links to WebsiteSectionTemplate.identifier
    # Note: Not required at DB level because WebPageLayout base records don't have this
    template_identifier = Char(
        max_length=100,
        description="Template identifier",
        index=True,
    )

    # Category (for organization in page builder UI)
    category = Selection(
        choices=[
            "Header",
            "Hero",
            "Features",
            "Content",
            "Gallery",
            "Pricing",
            "Team",
            "FAQ",
            "Contact",
            "Media",
            "Testimonials",
            "Social Proof",
            "CTA",
            "Navigation",
            "Layout",
            "Footer",
            "Ecommerce",
            "Custom",
        ],
        max_length=50,
        description="Section Category",
        default="Custom",
    )

    # User's customized settings for this section instance
    # This is the ONLY content stored - template is looked up at render time
    settings_data = JSON(
        description="User's customized section settings",
        default={},
    )

    # Position on page
    position = Selection(
        choices=["header", "main", "footer"],
        max_length=20,
        description="Position on the page",
        default="main",
    )

    async def create_from_template(
        cls,
        template_identifier: str,
        page_id: int = None,
        order: int = None,
        position: str = "main",
        **kwargs,
    ):
        """
        Create a new page section from a template.

        Only stores the template_identifier and initial settings - template content
        is looked up at render time. This allows theme switches to work instantly
        and template updates to apply immediately.

        Args:
            template_identifier: The WebsiteSectionTemplate identifier to use
            page_id: The WebPage to add this section to
            order: Display order (auto-calculated if not provided)
            position: Position on page (header, main, footer)

        Returns:
            The created WebsitePageSection instance
        """
        from fullfinity.engine.context import env_ctx

        env = env_ctx.get()

        if not page_id:
            raise ValueError("page_id must be provided")

        # Get the template to copy name, category, and default settings
        Template = get_model("WebsiteSectionTemplate")
        template = await Template.filter(identifier=template_identifier).first()
        if not template:
            raise ValueError(f"Template '{template_identifier}' not found")

        # Calculate order if not provided
        if order is None:
            existing = await cls.filter(page__id__eq=page_id).count()
            order = existing + 1

        # Create section - only store identifier and settings (no template content copy)
        section_data = {
            "name": template.name,
            "template_identifier": template_identifier,
            "category": template.category,
            "settings_data": template.default_settings or {},
            "order": order,
            "position": position,
            "page": page_id,
        }

        section = await cls.create(**section_data)

        return section

    async def _resolve_website(self):
        """Resolve the website this section belongs to. Overridden by blog module for blog_post support."""
        await self.fetch_related("page")
        if self.page:
            await self.page.fetch_related("website")
            return self.page.website
        return None

    async def render_preview(self, settings: dict = None):
        """
        Render this section with the provided settings for live preview.
        Called via execute endpoint from the page builder.

        Args:
            settings: Optional settings to use instead of stored settings_data

        Returns:
            dict with html and section_id keys
        """
        from jinja2 import Environment

        jinja_env = Environment()

        # Get the template - prefer theme's template over base
        Template = get_model("WebsiteSectionTemplate")
        template_record = None

        website = await self._resolve_website()

        # Try to get theme's template if we have a website with theme
        if website:
            await website.fetch_related("theme")
            if website.theme:
                await website.theme.fetch_related("theme_module")
                if website.theme.theme_module:
                    # Look for theme-specific template
                    template_record = await Template.filter(
                        identifier__eq=self.template_identifier,
                        source_module__id__eq=website.theme.theme_module.id,
                    ).first()

        # Fall back to any template with this identifier
        if not template_record:
            template_record = await Template.filter(identifier__eq=self.template_identifier).first()

        if not template_record:
            return {
                "error": f"Template '{self.template_identifier}' not found",
                "html": "",
            }

        # Build render context (minimal for preview)
        render_context = {
            "nav_items": [],
            "website_name": "Preview",
            "website_logo": None,
        }

        # Use provided settings or stored settings
        default_settings = template_record.default_settings or {}
        user_settings = settings if settings is not None else (self.settings_data or {})
        merged_settings = {**default_settings, **user_settings}

        try:
            template = jinja_env.from_string(template_record.template)
            section_html = template.render(settings=merged_settings, section_id=self.id, **render_context)
            return {"html": section_html, "section_id": self.id}
        except Exception as e:
            return {"error": str(e), "html": ""}
