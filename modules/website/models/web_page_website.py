# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.field_translation import json_path, overlay_json
from fullfinity.engine.jinja_filters import create_translate_function
from fullfinity.modules.website._template_macros import compile_template
from fullfinity.modules.website._seo import automatic_page_title
from fullfinity.modules.website._section_data import _resolve_dotted_callable


def _reserved_top_segments(db_name):
    """Top-level path segments owned by static (non-parameterised) routes for this DB.

    A page served from the catch-all at ``/<slug>`` is shadowed by any real route that
    claims the same first segment (``/help``, ``/blog``, ``/shop``, ``/app``, ``/api`` …),
    so those segments are reserved. Read from the per-DB route registry, which reflects
    exactly the modules installed on this database (no hand-maintained denylist).
    """
    # Imported lazily to avoid an import cycle (controller imports the model layer).
    from fullfinity.engine.controller import _db_route_registries, compose_controllers_for_db
    from fullfinity.engine.module_registry import get_installed_modules, get_module_load_order

    registry = _db_route_registries.get(db_name)
    if registry is None:
        # Not composed yet for this DB — build it once so validation still works.
        compose_controllers_for_db(db_name, get_installed_modules(db_name), get_module_load_order())
        registry = _db_route_registries.get(db_name) or {}

    segments = set()
    for methods in registry.values():
        for data in methods.values():
            path = data["info"].path or ""
            if "{" in path:  # skip parameterised routes, incl. the website's /{path:path} catch-all
                continue
            seg = path.strip("/").split("/", 1)[0].lower()
            if seg:
                segments.add(seg)
    return segments


class WebPageWebsite(Model):
    """Extends WebPage with website scope and SEO fields."""

    __inherit__ = "WebPage"

    @Model.validate("website")
    async def validate_website(self):
        """Every page that belongs to a site must say which one.

        The field is deliberately optional at the column, because SYSTEM pages — login,
        password reset — are shared by every site and correctly have none. For an ordinary
        page it is not optional at all, and leaving it blank did two silent things: the page
        was reachable from no site (the catch-all resolves a site first and filters by it),
        and it escaped the per-site slug uniqueness check below, which is written as "if this
        page has a website". So two blank-site pages could both claim `/about` and neither
        would ever be served.
        """
        if self.is_system or self.website_id:
            return
        raise ValidationError(t("Choose which website this page belongs to."))

    @Model.validate("slug")
    async def validate_slug(self):
        """Reject slugs that would be shadowed by an application route, or that collide
        with another page on the same website."""
        slug = (self.slug or "").strip().strip("/")
        if self.page_type:
            # Storefront template pages (shop / cart / product) are served by their own
            # routes at a fixed sentinel slug (``__shop__`` …). The page builder previews a
            # page at ``/<slug>``, so changing this slug would break the live preview (and it
            # serves no purpose — the page is never reached by slug). Pin it to the canonical
            # sentinel and reject any edit.
            expected = f"__{self.page_type}__"
            if slug != expected:
                raise ValidationError(
                    t("The URL of the {page_type} page is fixed and can't be changed.", page_type=self.page_type)
                )
            return
        if self.is_system:
            # Core system pages (login, …) belong to no site and are shared by all of them.
            return

        # The reserved-segment check is about the FIRST path segment, so the homepage — whose
        # slug is empty — has nothing to check and skips it. It does NOT skip the uniqueness
        # check below: "" is the site's root URL, and a site with two of them serves whichever
        # row came back first. Provisioning gives every new site a home page, so a second one
        # is now easy to create by hand; before that it took two deliberate steps and the
        # exemption went unnoticed.
        if slug:
            first = slug.split("/", 1)[0].lower()
            if first in _reserved_top_segments(env_ctx.get().db_name):
                raise ValidationError(
                    t("'/{first}' is reserved by the application and can't be used as a page URL.", first=first)
                )

        if self.website:
            q = get_model("WebPage").filter(slug=slug, website=self.website)
            if self.id:
                q = q.filter(id__neq=self.id)
            if await q.exists():
                if not slug:
                    raise ValidationError(
                        t("This website already has a home page. Edit that one instead of adding a second.")
                    )
                raise ValidationError(t("Another page on this website already uses '/{slug}'.", slug=slug))

    # Website this page belongs to
    website = ManyToOne(
        "Website",
        related_name="pages",
        on_delete="CASCADE",
        description="Website",
        searchable=True,
    )

    # Storefront template pages (shop / cart / product) are real, editable pages that
    # are rendered by their own application routes rather than served by slug. This marks
    # a page as one of those templates ("" for an ordinary CMS page). It exempts the page
    # from slug validation and from public catch-all resolution, and lets a route locate
    # its editable layout (e.g. Website.get_template_page("shop")).
    page_type = Char(
        max_length=50,
        default="",
        description="Storefront Page Type",
        hint="Marks a page as a storefront template (shop, cart, product). Empty for ordinary pages.",
    )

    # === SEO ===
    # The page renderer already reads meta_title / meta_description / og_image;
    # these declarations complete the feature (and fix the latent AttributeError
    # when the renderer touched them on a real page).
    # The three prose SEO fields are the merchant's own copy, translated PER RECORD like a
    # section's settings and like a blog post's SEO pair — two pages may carry the same
    # title and still need different translations. `og_image` and `canonical_url` are a URL
    # apiece and stay untranslated.
    meta_title = Char(
        max_length=255,
        description="Meta Title",
        hint="Title in browser tabs, search results and social shares; the site name is added after it "
             "(except on the home page). Falls back to the page name when empty.",
        translate=True,
    )
    meta_description = Text(
        description="Meta Description",
        hint="Search-result and social-share description (~155 chars).",
        translate=True,
    )
    meta_keywords = Char(
        max_length=255,
        description="Meta Keywords",
        hint="Comma-separated keywords (legacy; minor SEO value).",
        translate=True,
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

    standalone = Boolean(
        default=False,
        description="Standalone Page",
        hint="Hide the site header and footer. For a page whose only job is one action — a demo "
             "request, a checkout, a campaign landing page — where every other link is a way "
             "not to take it.",
    )

    async def delete(cls, records):
        """A site's homepage cannot be deleted out from under its own root URL.

        `Website.homepage` is SET NULL, so deleting it raises nothing and loses nothing
        visibly — the site simply stops having a `/`, and every visitor to the bare domain
        is bounced to the app from then on. The page is also the one a module ships, so the
        next update recreates it: the deletion does not even stay done. Replacing a homepage
        is still ordinary work — point the website at the new page first, then delete the old
        one, which is the sequence this message asks for.

        Scoped to pages a website actually POINTS at, not to every page whose slug happens to
        be empty: the pointer is what the root URL reads, and a site may keep an old draft
        home around. Module uninstall clears the pointer before its sweep, so this never
        stands in the way of removing the app.
        """
        websites = await get_model("Website").filter(homepage__in=[r.id for r in records]).all()
        if websites:
            # Re-read the blocked pages rather than naming them off `records`: a delete can
            # arrive from a queryset that fetched little more than ids, and an error path is
            # the last place that should be the thing to fail.
            homepage_ids = {w.homepage_id for w in websites}
            blocked = await get_model("WebPage").filter(id__in=list(homepage_ids)).all()
            raise UserError(
                t(
                    "Can't delete {pages}: still set as the homepage of {sites}. Point the "
                    "website at another page first.",
                    pages=summarize_list([r.name for r in blocked]),
                    sites=summarize_list([w.name for w in websites]),
                )
            )
        return await super().delete(records)

    async def action_open_page_builder(self):
        """Open the page builder for this page."""
        return {
            "type": "url",
            "url": f"/app/website/page-builder/{self.id}",
            "target": "self",
        }

    # === Page builder contract (see WebsiteBuilderContentType) ===

    @Model.client_callable
    async def builder_payload(self):
        """Everything the page builder needs to open this page."""
        await self.fetch_related("website")
        website = self.website
        slug = self.slug or ""
        return {
            "id": self.id,
            "name": self.name,
            "slug": slug,
            "website": (
                {"id": website.id, "identifier": website.identifier, "name": website.name} if website else None
            ),
            # A storefront template page is served by its own route at the sentinel slug it
            # is pinned to (/__shop__, /__product__), so "/<slug>" is its real public path
            # here exactly as it is for an ordinary page. The home page is the one special
            # case: its slug is empty.
            "preview_path": "/" if slug in ("", "/") else f"/{slug}",
            "sections_owner": {"field": "page", "id": self.id},
            "publish": {"kind": "switch", "value": bool(self.published)},
            "seo": {
                "meta_title": self.meta_title or "",
                "meta_description": self.meta_description or "",
                "og_image": self.og_image or "",
                "noindex": bool(self.seo_noindex),
            },
            # What the page emits when the overrides are empty — the same rule the render uses
            # (see _seo.automatic_page_title), so the placeholder is what visitors will see.
            "seo_placeholders": {
                "meta_title": automatic_page_title(
                    self.name,
                    website.name if website else None,
                    is_home=slug.strip("/") == "",
                    site_default_title=(website.translated("default_meta_title")
                                        if website and website.default_meta_title else None),
                ),
                "meta_description": (website.translated("default_meta_description")
                                     if website and website.default_meta_description else ""),
            },
            "labels": {"name": t("Page Name"), "slug_placeholder": "my-page"},
            # The app owns a storefront template's URL — editing it would only break the
            # route that serves it (see validate_slug).
            "slug_locked": bool(self.page_type),
        }

    @Model.client_callable
    async def builder_save_settings(self, values):
        """Write the builder's settings panel back onto this page."""
        vals = {
            "name": values.get("name"),
            "meta_title": values.get("meta_title") or "",
            "meta_description": values.get("meta_description") or "",
            # A page's social image is a URL field, so a picked attachment is stored by its
            # stable address rather than the signed one the picker displays.
            "og_image": get_model("WebsiteBuilderContentType").image_url_value(
                values.get("og_image")
            ),
            "published": bool(values.get("publish")),
            "seo_noindex": bool(values.get("noindex")),
        }
        # A pinned storefront slug never travels back — validate_slug would reject it anyway,
        # and the panel renders it read-only.
        if not self.page_type:
            vals["slug"] = values.get("slug") or ""
        await self.update(**vals)
        return {"ok": True}

    @Model.client_callable
    async def builder_list(cls, website_id):
        """Rows for the builder's Pages sidebar."""
        pages = await cls.filter(website__id__eq=website_id).order_by("name ASC").all()
        return [{"id": p.id, "name": p.name, "slug": p.slug or "", "page_type": p.page_type or ""} for p in pages]

    @Model.client_callable
    async def builder_resolve(cls, website_id, path):
        """The page this site serves at `path`, or None. Inverse of `preview_path`.

        Two spellings reach the same record for a route-backed page: an app serves the shop
        at `/shop` and the blog at `/blog`, while the builder previews them at their sentinel
        slugs (`/__shop__`). A visitor — and therefore a click in the preview — only ever sees
        the public one, so resolving the slug alone left every one of those pages unreachable.
        """
        slug = (path or "/").split("?")[0].split("#")[0].strip("/")
        page = await cls.filter(website__id__eq=website_id, slug__eq=slug).first()
        if page:
            return {"id": page.id}

        entry = await get_model("WebsiteTemplatePage").for_route(path)
        if entry:
            Website = get_model("Website")
            website = await Website.filter(id=website_id).first()
            # Provisioning here is deliberate: the page may not exist yet on a site created
            # before the app was installed, and "click it and it opens" should not depend on
            # whether anyone has visited that route since.
            page = await website.get_template_page(entry.page_type) if website else None
            if page:
                return {"id": page.id}
        return None

    @Model.client_callable
    async def builder_create(cls, website_id, name, slug, add_to_menu=False):
        """Create a page from the builder's sidebar, optionally linking it in the nav."""
        page = await cls.create(name=name, slug=slug, website=website_id, published=False)
        page = page[0]

        if add_to_menu:
            Website = get_model("Website")
            website = await Website.filter(id=website_id).first()
            if website and website.default_menu_id:
                await get_model("WebsiteMenuItem").create(
                    menu=website.default_menu_id,
                    label=name,
                    page=page.id,
                    sequence=100,  # at the end of the nav
                )

        return {"id": page.id, "name": page.name, "slug": page.slug or ""}

    @Model.client_callable
    async def action_translate_content(self):
        """Translate this page's copy — its sections and its own SEO text — with AI."""
        await self.fetch_related("page_blocks")
        return await get_model("WebPageLayout").translate_with_ai(self, self.page_blocks or [])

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
        # The merchant's own copy — a heading, a testimonial, a call to action — so it is
        # translated PER RECORD, addressed by path (`settings_data.heading`). Two sections
        # that both say "Get Started" are two different records and translate independently,
        # which is what the shared, English-text-keyed catalog could never express.
        #
        # The section's TEMPLATE defaults are the other half and stay in the catalog: those
        # are shipped by the module, so they are vocabulary and every section shares them.
        translate=True,
    )

    async def translate_with_ai(cls, owner, sections):
        """Translate a builder record's copy — its sections and its own translatable fields
        (a page's or a post's title and SEO text) — with AI. Every record type the page
        builder edits calls this one implementation.

        Writes into each SECTION's own `translations` blob, addressed by path
        (`settings_data.heading`), so a translation belongs to the section it was generated
        for. This used to write rows into the shared `Translation` table keyed by the English
        text, which meant two sections that both said "Get Started" shared one translation —
        and that one entry collided with the UI vocabulary of the same words. Per-record
        storage makes both impossible (see engine/field_translation.py). The page's meta goes
        into the PAGE's blob the same way, keyed by plain field name.

        A translation a human has already written is never replaced.
        """
        languages = await cls.translation_languages()
        per_record = await cls.translation_targets(owner, sections)
        if not per_record:
            raise UserError(t("No translatable text was found on this page."))

        translated_count = await cls.translate_targets(per_record, languages)
        if not translated_count:
            return {
                "type": "notify",
                "color": "blue",
                "message": t("Everything on this page is already translated."),
            }
        return cls.translated_message(translated_count, languages)

    async def translation_languages(cls):
        """The languages a Translate press writes into: every active one but the source."""
        Language = get_model("Language")
        languages = await Language.filter(active=True).exclude(code=SOURCE_LANGUAGE).all()
        if not languages:
            raise UserError(
                t("No other languages are active. Add one under Settings > Languages first.")
            )
        return languages

    def translated_message(cls, translated_count, languages):
        language_names = summarize_list([l.name or l.code for l in languages])
        return {
            "type": "notify",
            "color": "green",
            "message": t_plural(
                "Translated {count} text into {languages}.",
                "Translated {count} texts into {languages}.",
                count=translated_count,
                languages=language_names,
            ),
        }

    async def translation_targets(cls, owner, sections):
        """{record: {blob path: source text}} for a builder record and its sections.

        For a SECTION the paths come from its own template schema, so a colour, a URL or a
        layout flag is never sent to be translated; for the OWNER (a page, a post) they are
        whatever it declares translatable, keyed by plain field name.
        """
        Template = get_model("WebsiteSectionTemplate")
        per_record = {}

        # Whatever the owner itself declares as translatable — a page's prose SEO fields,
        # and whatever a module adds through `__inherit__`. Reading the declaration rather
        # than naming the fields is what lets that module's field be translated by this
        # button without touching this method.
        owner_meta = owner.translatable_values()
        if owner_meta:
            per_record[owner] = owner_meta

        for section in sections:
            template = await Template.filter(
                identifier=section.template_identifier
            ).first()
            if not template:
                continue
            text_keys = cls.translatable_setting_keys(template.schema)
            found = {}

            def collect(node, path, key=None, text_keys=text_keys, found=found):
                if isinstance(node, dict):
                    for k, v in node.items():
                        collect(v, path + [k], k)
                elif isinstance(node, list):
                    for i, item in enumerate(node):
                        collect(item, path + [i], key)
                elif isinstance(node, str) and key in text_keys and node.strip():
                    found[json_path("settings_data", *path)] = node

            collect(section.settings_data or {}, [])
            if found:
                per_record[section] = found
        return per_record

    async def translate_targets(cls, per_record, languages):
        """Translate every target into every language; the number of texts written.

        One AI call per language for ALL the targets, however many records they span: the
        same sentence on two pages is translated once and stored on each, which is the
        point — per-record storage is what keeps one page's wording from becoming another's,
        but one shared CALL is just efficient. A translation already there — a human's, or
        one made before — is never replaced.
        """
        from fullfinity.engine.field_translation import merged_blob
        from fullfinity.engine.translation import translate_strings_with_ai

        translated_count = 0
        for language in languages:
            wanted = {}
            for record, paths in per_record.items():
                stored = record.translations or {}
                for path, source in paths.items():
                    if (stored.get(path) or {}).get(language.code):
                        continue
                    wanted[source] = source
            if not wanted:
                continue

            results = await translate_strings_with_ai(
                wanted, language.code, language.name or language.code
            )

            for record, paths in per_record.items():
                stored = record.translations or {}
                updates = {}
                for path, source in paths.items():
                    if (stored.get(path) or {}).get(language.code):
                        continue
                    value = results.get(source)
                    if value and value != source:
                        updates[path] = {language.code: value}
                if updates:
                    await record.update(
                        translations=merged_blob(record.translations, updates)
                    )
                    translated_count += len(updates)
        return translated_count

    # Schema entry types whose value is prose. Everything else in a section's settings is a
    # colour, a URL, an icon name, a layout flag or a number, and translating one would break
    # the page rather than localize it.
    TEXT_SCHEMA_TYPES = ("text", "textarea", "richtext")

    def translatable_setting_keys(cls, schema) -> set:
        """The setting ids that hold prose, read from the section template's own schema.

        Descends `repeater` entries so a row's fields count too — that is where a
        testimonial's quote and author live.
        """
        keys = set()
        for entry in schema or []:
            if not isinstance(entry, dict):
                continue
            if entry.get("type") in cls.TEXT_SCHEMA_TYPES and entry.get("id"):
                keys.add(entry["id"])
            elif entry.get("type") == "repeater":
                keys |= cls.translatable_setting_keys(entry.get("fields") or entry.get("schema"))
        return keys

    # A locked section is a page's dynamic core (e.g. the product grid on the shop page).
    # The builder still lets the merchant configure its settings, but hides delete/reorder so
    # the page can't lose the content that makes it work. Set from the template's `locked` flag.
    locked = Boolean(
        default=False,
        description="Locked Section",
        hint="A locked section (a page's dynamic core) can be configured but not deleted or moved.",
    )

    async def create(cls, records):
        """A new section takes its template's sample text for every setting it was not given.

        Sample text is a starting point, copied in here and owned by the section from then on;
        a render never reads it (see `merge_section_settings`), so a theme switch or a theme
        update cannot change what this section says. Every route creates through here — the
        builder, `create_from_template`, a module's or the demo's data file — so a section a
        data file seeded with only its picture still starts with its words. A value the caller
        gave always wins."""
        await cls._take_sample_text(records)
        return await super().create(records)

    async def update(cls, records, **vals):
        """Settings written over a section keep the sample text for what they leave out.

        A data file that manages a page writes its section's `settings_data` again on every
        module update, with only the keys it sets — so the sample text copied in at creation
        would be lost and those settings render blank. So a data file's write takes the same
        fill as `create`. Every other write (the builder, an upgrade step, code) stores
        exactly what it was given."""
        from_file = any(record.ctx.get("from_data_file") for record in records or [])
        if "settings_data" not in vals or not records or not from_file:
            return await super().update(records, **vals)
        updated = []
        for record in records:
            filled = [{
                "template_identifier": vals.get("template_identifier", record.template_identifier),
                "page": record.page_id,
                "settings_data": vals["settings_data"],
            }]
            await cls._take_sample_text(filled)
            updated.extend(await super().update(
                [record], **{**vals, "settings_data": filled[0]["settings_data"]}
            ))
        return RecordList(updated)

    async def _take_sample_text(cls, records):
        """Fill each record's `settings_data` from the sample text of the template its site
        DRAWS (see `drawn_template`). A value the record already has always wins."""
        from fullfinity.modules.website._section_settings import (
            drawn_template, sample_settings, site_theme_module_id,
        )

        Page = get_model("WebPage")
        with elevate():
            for record in records:
                identifier = record.get("template_identifier")
                if not identifier:
                    continue
                page = record.get("page")
                page_id = page.id if isinstance(page, Model) else page
                site_id = None
                if page_id:
                    page_record = await Page.filter(id=page_id).first()
                    site_id = page_record.website_id if page_record else None
                template = await drawn_template(identifier, await site_theme_module_id(site_id))
                if template is None:
                    continue
                settings = sample_settings(template)
                settings.update(record.get("settings_data") or {})
                record["settings_data"] = settings

    async def create_from_template(
        cls,
        template_identifier: str,
        page_id: int = None,
        order: int = None,
        owner_field: str = None,
        owner_id: int = None,
        **kwargs,
    ):
        """
        Create a new page section from a template.

        Only stores the template_identifier and initial settings - template content
        is looked up at render time. This allows theme switches to work instantly
        and template updates to apply immediately.

        The section is attached through ``owner_field`` — the relation named by the
        content type's ``section_field`` (see WebsiteBuilderContentType). Every content
        type reaches this one path, so adding a type adds no branch here; ``page_id`` is
        the shorthand for the web-page case that predates the registry.

        Args:
            template_identifier: The WebsiteSectionTemplate identifier to use
            page_id: Shorthand for owner_field="page", owner_id=<id>
            order: Display order (auto-calculated if not provided)
            owner_field: The relation attaching the section (page, blog_post, lesson, …)
            owner_id: The id of the record that owns the section

        Returns:
            The created WebsitePageSection instance
        """
        if page_id:
            if owner_id and not (owner_field == "page" and owner_id == page_id):
                raise ValueError("Pass either page_id or owner_field/owner_id, not both")
            owner_field, owner_id = "page", page_id
        if not owner_field or not owner_id:
            raise ValueError("owner_field and owner_id must be provided")

        # Get the template to copy name, category, and default settings
        Template = get_model("WebsiteSectionTemplate")
        template = await Template.filter(identifier=template_identifier).first()
        if not template:
            raise ValueError(f"Template '{template_identifier}' not found")

        # Calculate order if not provided — scoped to whatever owns the section, so a
        # lesson's third block is third among ITS blocks, not among every page's.
        if order is None:
            existing = await cls.filter(**{f"{owner_field}__id__eq": owner_id}).count()
            order = existing + 1

        # The sample text is copied in by `create`, from the copy of the template the page's
        # theme draws, never read at render.
        starter = {}

        # Create section - only store identifier and settings (no template content copy)
        section_data = {
            "name": template.name,
            "template_identifier": template_identifier,
            "category": template.category,
            "settings_data": starter,
            "order": order,
            owner_field: owner_id,
            "locked": template.locked,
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

    @Model.client_callable
    async def starting_settings(self):
        """The settings this section would start with if it were added now: the sample text of
        the template its site draws — what the builder's Reset to defaults puts back.

        Asked of `_take_sample_text`, the step every new section goes through, so a reset and a
        newly added section cannot start from different words. Writes nothing; the builder
        saves the result like any edit."""
        records = [{"template_identifier": self.template_identifier, "page": self.page_id,
                    "settings_data": {}}]
        await type(self)._take_sample_text(records)
        return records[0]["settings_data"]

    @Model.client_callable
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
            # Section templates translate via the {{ t('…') }} global (see the live render
            # in web_website.py). The builder's in-place preview shows the source language,
            # so a passthrough translator is correct — it returns the source text (and still
            # applies {name} formatting kwargs) rather than raising 't is undefined'.
            "t": create_translate_function({}),
        }

        # A DYNAMIC section (shop grid, cart, product detail) needs runtime data a route normally
        # supplies — products, facets, a cart. Its template declares a `context_provider`
        # ("module.path:function"); call it with the website and merge the result so the section
        # renders with real data through the SAME in-place preview path as any static section
        # (no full-page reload). Static sections leave context_provider empty and skip this.
        if template_record.context_provider and website:
            try:
                provider = _resolve_dotted_callable(template_record.context_provider)
                if provider is not None:
                    render_context.update(await provider(website) or {})
            except Exception:
                # A provider failure must not break the whole preview — fall back to the
                # minimal context (the section may render sparse, but the builder stays usable).
                pass

        # Use provided settings or stored settings
        user_settings = settings if settings is not None else (self.settings_data or {})

        # Resolve the merchant's copy to the reader's language BEFORE the merge, so no theme
        # template has to change: `{{ t(settings.heading) }}` receives a value already in the
        # right language and `t()` passes it through.
        if settings is None:
            user_settings = overlay_json(
                self.translations,
                "settings_data",
                user_settings,
                self.translatable_setting_keys(template_record.schema),
            )

        from fullfinity.modules.website._section_settings import merge_section_settings

        # The live page's merge, so the builder shows exactly what the page will: setting
        # defaults under the section's own values, never the template's sample text.
        merged_settings = merge_section_settings(template_record, user_settings)

        try:
            # The same data the live page draws, for the settings being edited — so changing
            # Number of Posts or Category Filter updates the preview in place.
            render_context.update(await template_record.section_data(website, merged_settings, self.page_id))
            template = compile_template(template_record.template)
            section_html = template.render(settings=merged_settings, section_id=self.id, **render_context)
            return {"html": section_html, "section_id": self.id}
        except Exception as e:
            return {"error": str(e), "html": ""}
