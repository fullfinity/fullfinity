from fullfinity.engine.base import *


class WebsiteSectionTemplate(Model):
    """
    Section template - a blueprint for creating page sections.

    When a section is added to a page, the template content is COPIED
    to WebsitePageSection, making sections independent and resilient
    to template changes/deletion.
    """

    _verbose_name = "Section Template"
    _order_by = ["category ASC", "sequence ASC", "name ASC"]

    active = Boolean(default=True, description="Active")
    name = Char(
        max_length=255,
        description="Template Name",
        required=True,
    )
    identifier = Char(
        max_length=100,
        description="Unique Identifier",
        required=True,
        index=True,
    )
    # Module that provides this template (for theme overrides)
    source_module = ManyToOne(
        "Module",
        related_name="section_templates",
        description="Source Module",
        on_delete="CASCADE",
    )

    _unique_together = [("identifier", "source_module")]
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

    # Template content (Jinja2 with Bootstrap 5)
    template = Text(
        description="Jinja2 Template Content",
        required=True,
    )

    # Schema for section settings
    # [{"type": "text", "id": "heading", "label": "Heading", "default": "Welcome"}]
    schema = JSON(
        description="Schema defining editable settings",
        default=[],
    )

    # Default values for settings
    default_settings = JSON(
        description="Default values for settings",
        default={},
    )

    # UI metadata
    icon = Char(
        max_length=100,
        description="Icon name (e.g. IconPhoto)",
    )
    sequence = Integer(
        description="Display Order within category",
        default=10,
    )

    async def render_preview(self, theme_id: int = None):
        """
        Render the template with default settings for preview purposes.
        Returns HTML string that can be displayed in an iframe.

        Args:
            theme_id: Optional theme ID to include theme CSS and use theme's template override
        """
        from jinja2 import Environment

        jinja_env = Environment()
        settings = self.default_settings or {}

        # Create a mock section object for templates that use section.settings
        class MockSection:
            def __init__(self, settings_data):
                self.settings = settings_data
                self.settings_data = settings_data
                self.id = "preview"

        mock_section = MockSection(settings)

        # Minimal render context for preview
        from datetime import datetime

        render_context = {
            "section_id": "preview",
            "section": mock_section,
            "nav_items": [],
            "website_name": "Preview",
            "website_logo": None,
            "theme_variables": {},
            "now": datetime.now(),  # For footer copyright year
        }

        # Load theme CSS and potentially use theme's template if theme_id provided
        theme_css_links = ""
        template_html = self.template  # Default to this template's HTML
        theme_module_id = None

        if theme_id:
            WebsiteTheme = get_model("WebsiteTheme")
            theme = await WebsiteTheme.filter(id=theme_id).first()
            if theme:
                await theme.fetch_related("theme_module")
                if theme.theme_module:
                    theme_module_id = theme.theme_module.id
                    # Theme CSS file defines its own variables and styles
                    theme_css_links = (
                        f'<link href="/{theme.theme_module.identifier}/static/css/main.css" rel="stylesheet">'
                    )

                    # Check if theme provides an override for this template
                    # If this template is from base website module and theme has same identifier, use theme's
                    if self.source_module:
                        await self.fetch_related("source_module")
                        if self.source_module.identifier == "website":
                            # This is a base template - look for theme override
                            theme_template = await WebsiteSectionTemplate.filter(
                                identifier__eq=self.identifier, source_module__id__eq=theme_module_id
                            ).first()
                            if theme_template:
                                template_html = theme_template.template
                                settings = theme_template.default_settings or {}
                                # Update the mock section with new settings
                                mock_section = MockSection(settings)
                                render_context["section"] = mock_section

        try:
            template = jinja_env.from_string(template_html)
            section_html = template.render(settings=settings, **render_context)

            # Wrap in minimal HTML with Bootstrap CSS and theme CSS
            preview_html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link href="/core/static/src/css/bootstrap.min.css" rel="stylesheet">
    <link href="/core/static/dist/bootstrap-icons/bootstrap-icons.min.css" rel="stylesheet">
    {theme_css_links}
    <style>
        body {{ margin: 0; padding: 0; overflow: hidden; }}
        .preview-wrapper {{ transform-origin: top left; }}
    </style>
</head>
<body>
    <div class="preview-wrapper">
        {section_html}
    </div>
</body>
</html>"""
            return {"html": preview_html}
        except Exception as e:
            return {"html": f"<div style='padding: 20px; color: red;'>Preview error: {e}</div>"}
