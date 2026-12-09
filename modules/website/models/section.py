# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import create_translate_function
from fullfinity.modules.website._template_macros import compile_template
from fullfinity.modules.website._settings_safety import safe_link_settings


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
    # Shipped vocabulary the builder's section library shows ("Contact Form", "Hero
    # Banner"), so it is translated per record; a name an author typed is left alone.
    name = Char(
        max_length=255,
        description="Template Name",
        required=True,
        translate=True,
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

    # A Hero in the first slot hosts the overlay header (see `ff-overlay-host`), which means
    # the nav's ink is read against THIS section's background. Nothing published that fact, so
    # the overlay bar drew the palette's dark text — chosen for a solid bar — over whatever the
    # hero happened to be, and a photographic hero got a header you could not read.
    #
    # Declared on the template because the template author is who knows. "Auto" resolves at
    # render from the section's own settings (a `background_image` means a photo behind the
    # nav), which is right for a hero that is dark only when the site owner gives it an image.
    # A hero that is ALWAYS dark says so: the poster hero fills the frame with a photograph and
    # has no settings at all, so there is nothing to derive from and every heuristic gets it
    # wrong.
    overlay_tone = Selection(
        choices=["Auto", "Dark", "Light"],
        max_length=10,
        description="Overlay Header Tone",
        hint="Whether an overlay header sits on a dark or light background here. Auto reads it "
        "from the section's own background image.",
        default="Auto",
    )

    # Template content (Jinja2 with Bootstrap 5)
    template = Text(
        description="Jinja2 Template Content",
        required=True,
    )

    # Schema for section settings
    # [{"type": "text", "id": "heading", "label": "Heading", "default": "Welcome"}]
    #
    # A theme that declares NO schema for an identifier inherits the base module's (see
    # `_inherit_schema_from_base`). That default is deliberate: every theme used to
    # copy-paste all ~30 schemas, so drift was what copy-paste produced — 40 of ~90
    # identifier/theme pairs had diverged, including three themes that independently
    # "decided" a footer needs no link columns. Inheriting on omission makes the lazy path
    # the correct one, and a theme writes a schema only where it genuinely differs.
    #
    # A field's `id` is a STORAGE KEY, not a design decision: it is what lets a page's
    # settings_data survive a theme switch. Themes relabel freely (`label`), offer a subset,
    # and add new fields for new concepts — but renaming an existing concept's id strands
    # user content and buys nothing. All three themes had renamed the FAQ's `items` to
    # `questions` while keeping the identical label and type, which emptied every FAQ on
    # theme switch.
    # Each entry is `{type, id, label}` plus the type's own options. An entry may also carry
    # `content: true`, which says the value is WORDS A READER SEES rather than configuration.
    # That changes when its default applies: content defaults are seeded onto the page as
    # starter copy when the section is added, and are NOT a render-time fallback — otherwise a
    # page that leaves a heading blank shows whichever page's sentence the section was authored
    # from. See `content_setting_keys` in the website routes for the whole argument.
    schema = JSON(
        description="Schema defining editable settings",
        default=[],
    )

    # Set when `schema` was inherited rather than declared by this record's module.
    # Needed because the two cases are indistinguishable by inspection once the base
    # vocabulary moves on: a stale inherited copy and a theme's own schema both simply
    # differ from the current base. Without this bit, refreshing on re-import would clobber
    # a theme that had deliberately declared its own settings.
    schema_inherited = Boolean(
        default=False,
        description="Schema Inherited From Base",
    )

    # Default values for settings
    default_settings = JSON(
        description="Default values for settings",
        default={},
    )

    # The same bit as `schema_inherited`, for the same reason, on the other half of a
    # section. Schema and defaults are inherited together — a schema without its defaults is
    # only half a section — so they have to STAY in step together too. Without this flag an
    # inherited copy freezes at install time: correcting the base's own shipped content would
    # reach new installs only, with no way to tell a stale inherited copy apart from a theme's
    # deliberate choice.
    #
    # That is not hypothetical on either half. The schema flag exists because 40 of ~90
    # theme/identifier pairs had drifted; this one exists because the base footer shipped our
    # brand name as a customer's placeholder company, and because the same footer's three link
    # columns live here — defaults are content, not decoration, and going stale is not cosmetic.
    defaults_inherited = Boolean(
        default=False,
        description="Default Settings Inherited From Base",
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

    # A "core" template renders a page's dynamic content (the shop product grid, the cart,
    # the product detail block). It is seeded onto its storefront page automatically, is
    # hidden from the "Add Section" palette (a merchant never adds a second one), and the
    # sections created from it are locked (configurable, but not deletable/movable).
    locked = Boolean(
        default=False,
        description="Core Section Template",
        hint="A dynamic-core template: auto-seeded onto its page, hidden from the palette, locked once placed.",
    )

    # WHERE this template may be used. A page band and site chrome are rendered by different
    # paths — chrome is compiled with the behaviour macros (`chrome_nav_links`,
    # `chrome_social`) prepended and a chrome context, a page section is not — so offering a
    # footer in the "Add Section" palette produced a card reading "Preview error:
    # 'chrome_nav_links' is undefined", and adding one would have placed a template on a page
    # that cannot render there.
    #
    # Declared, not inferred from `category`. Category is a closed Selection used for GROUPING
    # in the palette, and three separate pickers had come to key on its values ("Header",
    # "Footer", "Navigation") to decide what a template IS — which no third-party template can
    # join, because it cannot add a category value. A module or theme shipping its own section
    # leaves this at "Page" and it appears in the palette; a module shipping chrome says so.
    slot = Selection(
        choices=["Page", "Header", "Footer", "Navigation"],
        default="Page",
        max_length=20,
        description="Usable As",
        hint=(
            "Page — added to a page's body from the Add Section palette. Header / Footer / "
            "Navigation — site chrome, chosen in the website's own settings."
        ),
    )

    # A DYNAMIC section's content is not a pure function of its settings — it needs runtime data
    # (a product catalog, a cart, a representative product) that a route normally supplies. Such a
    # section names a provider here as "module.path:function"; it is called `fn(website)` and must
    # return the extra render context the template needs. The page builder's live preview resolves
    # and merges it, so a dynamic section updates IN PLACE like any static one (no full reload).
    # Static sections (content = f(settings)) leave this empty. See docs: views/section-context.
    context_provider = Char(
        max_length=255,
        description="Preview Context Provider",
        hint="module.path:function that builds a dynamic section's render context for live preview.",
    )

    # A section whose content is DATA chosen by its settings (the latest posts, filtered by a
    # category the owner picked) and which may sit on ANY page, so no route supplies it. Called
    # `fn(website, settings, page_id)` with the section's resolved settings wherever it renders —
    # the live page, the builder's preview, a mega menu (no page there) — so they cannot
    # disagree. Its result is the render context for this section alone; nothing is written
    # into the saved settings. Answered through `section_data`, which another module extends to
    # supply data to a section it does not own.
    #
    # Distinct from `context_provider`, which stands in for data a ROUTE supplies on the live
    # page (/shop, /blog) and so runs only in the preview: calling that one live would query the
    # catalogue a second time on every shop page. See docs: modules/website-themes.
    data_provider = Char(
        max_length=255,
        description="Data Provider",
        hint="module.path:function called with the website, the section's settings and its page "
        "that returns the data the section shows, on the live page and in the builder.",
    )

    async def section_data(self, website, settings: dict, page_id=None) -> dict:
        """The render context this section's data comes in — `{}` for a section with none.

        The ONE call every render path makes (the live page, the builder's preview of a saved
        section and of a new one, a mega menu), so a section shows the same records wherever it
        is drawn. `website` is the site rendering it (may be None in a builder with no site
        chosen); `page_id` the page it sits on, None in a mega menu.

        The declared `data_provider` answers for the template's own module. A module that adds
        data to a section it does NOT own — it depends on the module that ships it, and that
        module cannot name it — extends this method: check `self.identifier`, merge onto
        `await super().section_data(...)`, and pass every other section through untouched.

        A spec that names nothing raises rather than rendering the section empty — an empty
        section is exactly the failure that went unnoticed.
        """
        from fullfinity.modules.website._section_data import _resolve_dotted_callable

        spec = self.data_provider
        if not spec:
            return {}
        provider = _resolve_dotted_callable(spec)
        if provider is None:
            raise ConfigurationError(  # i18n: diagnostic — a module's declaration, read by its author
                f"Section template '{self.identifier}' names data_provider '{spec}', "
                "which is not an importable 'module.path:function'."
            )
        return await provider(website, dict(settings or {}), page_id) or {}

    async def _inherit_schema_from_base(cls, vals):
        """Fill an omitted `schema` AND `default_settings` from the base record.

        Called on create and update so a theme that ships only markup stays in step with the
        base vocabulary across upgrades, rather than freezing a copy taken at install time.
        No-op for the base record itself and for any record that declares its own.

        The two are inherited together because a schema without its defaults is only half a
        section. A theme that shipped markup and no defaults produced a template that was
        perfectly configurable and completely empty — a footer style named "Columns" with no
        columns, because the base's three shipped columns live in `default_settings` and only
        `schema` was being inherited. The omission is invisible: the section renders, the
        editor offers every field, and the page shows an empty band.
        """
        identifier = vals.get("identifier")
        wants_schema = not vals.get("schema")
        wants_defaults = not vals.get("default_settings")
        if not identifier or not (wants_schema or wants_defaults):
            return
        Module = get_model("Module")
        with elevate():
            base_module = await Module.filter(identifier="website").first()
            if not base_module:
                return
            source = vals.get("source_module")
            source_id = source.id if hasattr(source, "id") else source
            if source_id and int(source_id) == int(base_module.id):
                return  # the base record has nothing to inherit from
            base_record = await cls.filter(
                identifier=identifier, source_module=base_module.id
            ).first()
        if not base_record:
            return
        if wants_schema and base_record.schema:
            vals["schema"] = base_record.schema
            vals["schema_inherited"] = True
        if wants_defaults and base_record.default_settings:
            vals["default_settings"] = base_record.default_settings
            vals["defaults_inherited"] = True

    @staticmethod
    def _take_text_defaults_as_sample(vals):
        """Move a text setting's `default` out of the schema into the sample text.

        A text, image, link or list setting's starting value is SAMPLE TEXT: copied onto a
        section when it is created and owned by it, never applied at render (see
        `merge_section_settings`). Declared as a schema `default` it would be applied at
        render — and change what existing pages say whenever the theme drawing them changes.
        So it is moved here, for every theme, ours or a store's, rather than refused."""
        from fullfinity.modules.website._section_settings import CONTENT_SETTING_TYPES

        schema = vals.get("schema")
        if not isinstance(schema, list):
            return {}
        moved, cleaned = {}, []
        for entry in schema:
            if (
                isinstance(entry, dict) and entry.get("type") in CONTENT_SETTING_TYPES
                and entry.get("id") and "default" in entry
            ):
                entry = dict(entry)
                moved[entry["id"]] = entry.pop("default")
            cleaned.append(entry)
        if moved:
            vals["schema"] = cleaned
        return moved

    @staticmethod
    def _add_sample(vals, moved):
        if moved:
            sample = dict(vals.get("default_settings") or {})
            for key, value in moved.items():
                sample.setdefault(key, value)
            vals["default_settings"] = sample
            vals["defaults_inherited"] = False

    async def create(cls, records):
        for vals in records:
            moved = cls._take_text_defaults_as_sample(vals)
            await cls._inherit_schema_from_base(vals)
            cls._add_sample(vals, moved)
        return await super().create(records)

    async def update(cls, records, **vals):
        """Keep an inheriting record in step with the base vocabulary across re-imports.

        Section templates re-import on every upgrade, and a theme that ships only markup
        sends no `schema` — so without this its copy would freeze at whatever the base
        declared the day it was installed, and drift would creep back in.

        Declaring a schema (any write that carries one) opts the record out permanently;
        only records still flagged as inheriting are refreshed. `default_settings` follows the
        identical rule under its own flag, so a correction to the base's shipped content
        reaches every inheriting theme rather than only new installs.

        Each half is decided independently: a theme may declare its own schema while
        inheriting the base's content, or the reverse.
        """
        moved = cls._take_text_defaults_as_sample(vals)
        if moved and "default_settings" not in vals:
            # Each record keeps the sample it has (its own or inherited) plus the moved text.
            # Written one record at a time, through this same method, with the text already
            # out of the schema.
            for record in records:
                own = dict(vals, default_settings=dict(record.default_settings or {}))
                cls._add_sample(own, moved)
                await cls.update([record], **own)
            return RecordList(list(records))
        cls._add_sample(vals, moved)
        if "schema" in vals:
            vals.setdefault("schema_inherited", False)
        if "default_settings" in vals:
            vals.setdefault("defaults_inherited", False)
        result = await super().update(records, **vals)

        for record in records:
            # Nothing to resolve for a record that declares both halves itself.
            owns_schema = record.schema and not record.schema_inherited
            owns_defaults = record.default_settings and not record.defaults_inherited
            if owns_schema and owns_defaults:
                continue
            patch = {"identifier": record.identifier, "source_module": record.source_module_id}
            # Neither key goes into the patch, so the resolve fills BOTH and each is then
            # applied under its own flag.
            await cls._inherit_schema_from_base(patch)
            changes = {}
            if (
                "schema" not in vals
                and record.schema_inherited
                and patch.get("schema")
                and patch["schema"] != record.schema
            ):
                changes["schema"] = patch["schema"]
                changes["schema_inherited"] = True
            if "default_settings" not in vals and patch.get("default_settings"):
                fresh = patch["default_settings"]
                # Fill when empty, and keep in step once inherited. The second half is what
                # carries a correction to the base's own content — a placeholder company
                # name, a footer's link columns — to sites that took the old copy.
                inheriting = record.defaults_inherited or not record.default_settings
                if inheriting and fresh != record.default_settings:
                    changes["default_settings"] = fresh
                    changes["defaults_inherited"] = True
            if changes:
                await super().update([record], **changes)

        # Propagate FROM the source, because pulling cannot work here. A theme's record is
        # re-resolved only when something writes it, and the importer does not rewrite an
        # entry whose YAML is unchanged — so a corrected base would sit there until that
        # theme happened to change for an unrelated reason.
        #
        # A ledger migration cannot cover it either: the ledger replays BEFORE the data
        # import, so a migration reading the base's content sees the OLD value. Pushing from
        # the base is the one trigger that reliably fires, since the base record is precisely
        # the one whose YAML changed. (The migration's job is therefore only to set the flag
        # on copies made before it existed; the push then carries the value.)
        if "default_settings" in vals or "schema" in vals:
            await cls._push_inherited_halves(records)
        return result

    #: The two halves a theme may inherit: the value, and the flag saying it is inherited.
    #: Both are pushed by the same code because they fail the same way and the docstring
    #: above already promises they behave alike — `schema` was left out, so a corrected base
    #: SCHEMA never reached an inheriting theme. It sat there until that theme's own YAML
    #: changed for some unrelated reason, which for one pack was a rename two hours later and
    #: for another was never: the base said "a YouTube, Vimeo or direct link" while the theme
    #: the site actually rendered still told the merchant "a direct .mp4 or .webm file. A
    #: YouTube or Vimeo link will not play here".
    _INHERITED_HALVES = (("schema", "schema_inherited"), ("default_settings", "defaults_inherited"))

    async def _push_inherited_halves(cls, records):
        """Copy a base record's schema and defaults onto the themes inheriting them."""
        Module = get_model("Module")
        with elevate():
            base_module = await Module.filter(identifier="website").first()
            if not base_module:
                return
            for record in records:
                if record.source_module_id != base_module.id:
                    continue
                for value_field, flag_field in cls._INHERITED_HALVES:
                    fresh = getattr(record, value_field)
                    if not fresh:
                        continue
                    inheritors = await cls.filter(
                        identifier=record.identifier, **{flag_field: True}
                    ).all()
                    stale = [
                        node for node in inheritors
                        if node.source_module_id != base_module.id
                        and getattr(node, value_field) != fresh
                    ]
                    if stale:
                        # `super()`, so the inherited flag survives: routing this through
                        # `cls.update` would read the schema in `vals` as the theme declaring
                        # one of its own and opt it out of inheritance permanently.
                        await super().update(stale, **{value_field: fresh})

    @Model.client_callable
    async def render_preview(self, theme_id: int = None):
        """
        Render the template with default settings for preview purposes.
        Returns HTML string that can be displayed in an iframe.

        Args:
            theme_id: Optional theme ID to include theme CSS and use theme's template override
        """
        from jinja2 import Environment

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
            "now": utc_now(),  # For footer copyright year
            # Templates translate via the {{ t('…') }} global (see the live render in
            # web_website.py). The builder preview shows the source language, so a
            # passthrough translator is correct — it returns the English source text
            # (and still applies {name} formatting kwargs) rather than crashing.
            "t": create_translate_function({}),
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
                            theme_template = await get_model("WebsiteSectionTemplate").filter(
                                identifier__eq=self.identifier, source_module__id__eq=theme_module_id
                            ).first()
                            if theme_template:
                                template_html = theme_template.template
                                settings = theme_template.default_settings or {}
                                # Update the mock section with new settings
                                mock_section = MockSection(settings)
                                render_context["section"] = mock_section

        # With no theme, Bootstrap's stock blue is off-brand for these previews.
        # Apply the product's monochrome (near-black) palette so the "Add Section"
        # thumbnails read as our brand rather than default Bootstrap. A real theme
        # ships its own colors via main.css, so only do this when none is loaded.
        brand_style = ""
        if not theme_css_links:
            render_context["theme_variables"] = {"primary": "#1a1a1a", "secondary": "#495057"}
            brand_style = """
        :root {
            --bs-primary: #1a1a1a; --bs-primary-rgb: 26,26,26;
            --bs-link-color: #1a1a1a; --bs-link-color-rgb: 26,26,26;
            --bs-link-hover-color: #000000;
        }
        .btn-primary { --bs-btn-bg: #1a1a1a; --bs-btn-border-color: #1a1a1a; --bs-btn-hover-bg: #000; --bs-btn-hover-border-color: #000; --bs-btn-active-bg: #000; --bs-btn-active-border-color: #000; }
        .btn-outline-primary { --bs-btn-color: #1a1a1a; --bs-btn-border-color: #1a1a1a; --bs-btn-hover-bg: #1a1a1a; --bs-btn-hover-border-color: #1a1a1a; --bs-btn-active-bg: #1a1a1a; }
        .text-primary { color: #1a1a1a !important; }
        .bg-primary { background-color: #1a1a1a !important; }
        a { color: #1a1a1a; }
        a:hover { color: #000; }
"""

        try:
            template = compile_template(template_html)
            section_html = template.render(
                settings=safe_link_settings(self.schema, settings), **render_context
            )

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
        /* A section thumbnail is a crop of one section, not a page, so it opts out of the
           shell's box — otherwise a boxed theme centres and narrows every thumbnail in the
           picker. This document is assembled by hand and never passes through the shell,
           which is why it stamps its own surface class. */
        body.ff-surface-preview {{ --theme-content_width: none; }}
        body {{ margin: 0; padding: 0; overflow: hidden; }}
        .preview-wrapper {{ transform-origin: top left; }}
        {brand_style}
    </style>
</head>
<body class="ff-surface-preview">
    <div class="preview-wrapper">
        {section_html}
    </div>
</body>
</html>"""
            return {"html": preview_html}
        except Exception as e:
            return {"html": f"<div style='padding: 20px; color: red;'>Preview error: {e}</div>"}

    @Model.client_callable
    async def render_fragment(self, settings: dict = None, theme_id: int = None, website_id: int = None,
                              page_id: int = None):
        """Render just this section's HTML fragment — no surrounding page document.

        Used by the page builder to add or live-edit a NOT-YET-SAVED section IN PLACE: the
        fragment is injected into (or swapped within) the preview iframe instead of reloading the
        whole page. Mirrors how a saved section is rendered (theme override + settings), but from
        the template + supplied settings, since there is no WebsitePageSection record yet.

        `website_id` and `page_id` are the site and page being edited: a section that shows data
        (Blog Grid, its latest posts) draws that site's records — see `section_data`.

        Returns ``{"html": <fragment>}`` (or ``{"error", "html": ""}``).
        """
        template_html = self.template
        # The record whose markup is drawn — a theme's override when it has one — is also the one
        # whose data is asked for, so a theme section gets its own module's data.
        rendered = self
        merged = {**(self.default_settings or {}), **(settings or {})}

        # Prefer a theme override of this base template, matching the live render.
        if theme_id:
            WebsiteTheme = get_model("WebsiteTheme")
            theme = await WebsiteTheme.filter(id=theme_id).first()
            if theme:
                await theme.fetch_related("theme_module")
                if theme.theme_module and self.source_module:
                    await self.fetch_related("source_module")
                    if self.source_module.identifier == "website":
                        override = await get_model("WebsiteSectionTemplate").filter(
                            identifier__eq=self.identifier, source_module__id__eq=theme.theme_module.id
                        ).first()
                        if override:
                            template_html = override.template
                            rendered = override
                            merged = {**(override.default_settings or {}), **(settings or {})}

        class MockSection:
            def __init__(self, s):
                self.settings = s
                self.settings_data = s
                self.id = "new"

        render_context = {
            "section_id": "new",
            "section": MockSection(merged),
            "nav_items": [],
            "website_name": "Preview",
            "website_logo": None,
            "theme_variables": {},
            "now": utc_now(),
            # Passthrough translator so {{ t('…') }} in section templates renders the
            # source language in the live-edit preview instead of raising 't is undefined'.
            "t": create_translate_function({}),
        }

        try:
            # Sanitised before the provider sees them, as on the live page: a provider may hand
            # back what it was given (a card's link) for the template to draw.
            safe_settings = safe_link_settings(self.schema, merged)
            website = await get_model("Website").filter(id=website_id).first() if website_id else None
            render_context.update(await rendered.section_data(website, safe_settings, page_id))
            template = compile_template(template_html)
            html = template.render(settings=safe_settings, **render_context)
            return {"html": html}
        except Exception as e:
            return {"error": str(e), "html": ""}
