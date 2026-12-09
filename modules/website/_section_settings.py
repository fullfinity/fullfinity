# SPDX-License-Identifier: Apache-2.0
"""What a website section, header or footer is rendered with — one answer for the live page,
the builder's preview and the theme showcase."""

from fullfinity.modules.website._settings_safety import safe_link_settings


# Kinds of setting whose value is WORDS OR MEDIA a reader sees. They never declare a schema
# `default` (the views gate refuses one): their starting value is a template's sample text,
# copied into a section when it is created, so an unset one renders unset.
CONTENT_SETTING_TYPES = frozenset(
    {"text", "textarea", "richtext", "url", "image", "icon", "email", "repeater"}
)


def merge_section_settings(template_record, saved_settings=None, draft=None) -> dict:
    """What a section, header or footer is rendered with, lowest precedence first.

    A theme changes how a site looks, never what it says. So the only defaults applied here
    are the template's SETTING defaults (`default:` on a `schema` entry), which answer what an
    unset option means (show the buttons, how dark the overlay) and belong to the shared
    section. A template's `default_settings` is SAMPLE TEXT: the starting point a section is
    created with (`create_from_template`, the builder, a theme's header when it is adopted),
    stored on the section from then on, and never read at render.

    Reading it at render made a page's words depend on the active theme: a hero that had saved
    only its picture read "Build Something Amazing" (the base sample a theme inherited) until
    the theme shipped its own sample text, and then read that theme's sentence, while the next
    page, which had saved its words, kept them. A per-field `content: true` flag was meant to
    stop it and had to be remembered on every field; the shared hero's text never carried it.
    """
    schema = template_record.schema or []
    settings = {
        entry["id"]: entry["default"]
        for entry in schema
        if isinstance(entry, dict) and "id" in entry and "default" in entry
    }
    settings.update(saved_settings or {})
    settings.update(draft or {})
    # Links last, over every layer: a stored value, a draft and a shipped default all reach
    # an `href` the same way. See `_settings_safety`.
    return safe_link_settings(schema, settings)


def sample_settings(template_record) -> dict:
    """The sample text a NEW section, header or footer is created with: the template's
    `default_settings`, copied onto it and owned by it from then on (see
    `merge_section_settings` for why it is never a render-time fallback). Setting defaults are
    not copied — an option the section never chose keeps following the shared section."""
    return dict(template_record.default_settings or {})


async def site_theme_module_id(site_id=None):
    """The theme module a site draws its templates from, or None. With no site, the default
    one: a section a data file seeds before its page has a site is drawn there."""
    from fullfinity.engine.base import get_model

    Website = get_model("Website")
    site = await Website.filter(id=site_id).first() if site_id else None
    if site is None:
        site = await Website.filter(is_default=True, active=True).first()
    if site is None or not site.theme_id:
        return None
    await site.fetch_related("theme")
    return site.theme.theme_module_id if site.theme else None


async def drawn_template(identifier, theme_module_id):
    """The template a page renders for `identifier`: the theme's copy when it ships one, else
    the base website module's, else any (identifiers are namespaced) — the render's order."""
    from fullfinity.engine.base import get_model

    Template = get_model("WebsiteSectionTemplate")
    if theme_module_id:
        template = await Template.filter(
            identifier__eq=identifier, source_module__id__eq=theme_module_id
        ).first()
        if template:
            return template
    base = await get_model("Module").filter(identifier__eq="website").first()
    if base:
        template = await Template.filter(
            identifier__eq=identifier, source_module__id__eq=base.id
        ).first()
        if template:
            return template
    return await Template.filter(identifier__eq=identifier).first()
