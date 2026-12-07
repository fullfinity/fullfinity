# SPDX-License-Identifier: Apache-2.0
"""Every field a section's editor offers must be read by the markup that section renders.

This is the same defect as the dead THEME settings — a control that renders, saves, and
changes nothing — one level down, on section settings, and it was never audited. Typing an
Eyebrow into a hero did nothing in four templates: the field was in the shared schema, three
themes drew it, and the base plus Boxy never did.

It is invisible from either side. The editor is generated from the schema, so it always looks
complete; the template renders fine, because a field it ignores costs it nothing. Only a
person typing into the control and staring at the page finds it.

`_KNOWN_UNBUILT` is the honest part: those settings promise a feature that was never built,
which is a product decision (build it, or drop the setting), not something to fix silently by
deleting the field and stranding whatever a site has already saved under it. The list only
ever shrinks — anything NOT on it fails, so a new dead field cannot be added quietly.

Run: ./fullfinity-server -c config.yaml test --module website -k section_fields
"""

import glob
import os
import re

import yaml

from fullfinity.engine.testing import TestCase

_MODULES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

# Read by a route rather than by markup — the form handler mails the submission and shows the
# confirmation, so the template never touches either.
_SERVER_SIDE = {"send_to_email", "success_message"}

# Settings whose feature does not exist yet, as (identifier, field). Each is a control a site
# owner can set today with no effect. Fixing one means BUILDING it — the pricing toggle needs
# a monthly/yearly switch and per-plan yearly prices wired up — or removing the field, which
# strands any value already saved under that key. Shrink this list; never grow it.
_KNOWN_UNBUILT = {
    ("pricing", "show_toggle"),          # needs the switch + plans.yearly_price rendering
    ("hero_centered", "heading_color"),  # per-section colour override, obsidian only
    ("hero_centered", "subheading_color"),
    ("process", "show_connectors"),
    ("section_heading", "heading_size"),
    ("services", "hover_effect"),
}


def _templates():
    """(identifier, module, schema, markup) for every section template that ships one."""
    def load(path):
        return {
            record["identifier"]: record
            for record in (yaml.safe_load(open(path, encoding="utf-8")) or [])
            if record.get("identifier")
        }

    base = load(os.path.join(_MODULES, "website", "templates", "section_templates.yaml"))
    out = []
    for path in sorted(glob.glob(os.path.join(_MODULES, "website*", "templates", "section_templates.yaml"))):
        module = os.path.basename(os.path.dirname(os.path.dirname(path)))
        for identifier, record in load(path).items():
            # A theme that declares no schema inherits the base's, so it is held to it too.
            schema = record.get("schema") or (base.get(identifier) or {}).get("schema")
            markup_path = os.path.join(os.path.dirname(path), record.get("template") or "")
            if not schema or not os.path.exists(markup_path):
                continue
            with open(markup_path, "r", encoding="utf-8") as fh:
                markup = fh.read()
            out.append((identifier, module, schema, _with_called_macros(markup),
                        record.get("default_settings") or {}))
    return out


def _section_macro_bodies():
    """`{name: body}` for the macros prepended to every section before it compiles."""
    path = os.path.join(_MODULES, "website", "templates", "_section_macros.jinja")
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        source = fh.read()
    return {
        m.group(1): m.group(0)
        for m in re.finditer(r"\{%-?\s*macro\s+(\w+)\(.*?\{%-?\s*endmacro\s*-?%\}", source, re.DOTALL)
    }


def _with_called_macros(markup: str) -> str:
    """The markup a section actually renders with: its own source plus any shared macro it calls.

    The renderer prepends `_section_macros.jinja` before compiling, so a template that calls
    `media_slot(settings)` genuinely does read `image`, `image_alt` and `video_url` — through
    the macro. Scanning the file alone reported those as dead fields and would have pushed the
    markup back into twelve copies to satisfy the audit.

    Only the macros a template CALLS are appended: appending the file wholesale would make
    every template look like it reads every field the macros touch, which is exactly the gap
    this audit exists to find (five packs whose hero ignored `video_url` are how it was found).
    """
    bodies = _section_macro_bodies()
    called = [body for name, body in bodies.items() if re.search(rf"\b{name}\s*\(", markup)]
    return markup + "\n" + "\n".join(called) if called else markup


def _reads(markup: str, name: str) -> bool:
    return bool(
        re.search(
            rf"settings(?:\.{re.escape(name)}\b"
            rf"|\[[\"']{re.escape(name)}[\"']\]"
            rf"|\.get\([\"']{re.escape(name)}[\"'])",
            markup,
        )
    )


class TestSectionFieldsAreRendered(TestCase):
    def test_every_offered_field_is_read_by_its_template(self):
        templates = _templates()
        self.assertTrue(templates, "no section templates found — this audit would be vacuous")

        dead = []
        for identifier, module, schema, markup, _defaults in templates:
            # chrome_social() resolves show_social and every social_* key dynamically, so a
            # template calling it reads them all without naming any.
            social_ok = "chrome_social(" in markup
            for field in schema:
                name = field.get("id")
                if not name or name in _SERVER_SIDE:
                    continue
                if social_ok and (name == "show_social" or name.startswith("social_")):
                    continue
                if (identifier, name) in _KNOWN_UNBUILT or _reads(markup, name):
                    continue
                dead.append(f"{module} > {identifier} > {name}")

        self.assertFalse(
            dead,
            f"{len(dead)} section setting(s) are offered in the editor but never read by the "
            f"template that renders them, so changing them does nothing:\n  "
            + "\n  ".join(sorted(dead)[:20])
            + "\nRender the field, or — if the feature genuinely does not exist yet — add it "
            "to _KNOWN_UNBUILT with the reason, so it is a recorded gap rather than a "
            "surprise for whoever types into it.",
        )

    def test_the_unbuilt_list_names_only_fields_that_still_exist(self):
        """A stale entry would silently excuse a field that has since been renamed or
        removed, which is how an allowlist rots into a blindfold."""
        offered = {
            (identifier, field.get("id"))
            for identifier, _module, schema, _markup, _defaults in _templates()
            for field in schema
            if field.get("id")
        }
        stale = sorted(entry for entry in _KNOWN_UNBUILT if entry not in offered)
        self.assertFalse(
            stale, f"_KNOWN_UNBUILT names fields no schema offers any more: {stale}"
        )


# Content a template ships and renders, that no schema field exposes — so a site owner sees
# it on the page and has no control for it. Each needs a schema entry built, not deleted:
# removing the default would take away content that is already live on people's sites.
_KNOWN_UNEDITABLE = {
    # These two ARE declared by the base. Three themes copied the base schema and dropped
    # them while keeping the defaults and the markup, which is the copy-paste drift that
    # schema inheritance exists to prevent. Fix by restoring the field to those themes.
    ("contact_form", "fields"),
    ("footer", "link_columns"),
}


class TestShippedContentIsEditable(TestCase):
    """Content a template ships must have a control that edits it.

    A key in `default_settings` that no schema field declares renders on the page and is
    invisible to the editor: the site owner sees copy they cannot change, with nothing
    indicating why. It is the mirror image of a dead setting — there the control had no
    effect, here the effect has no control.

    It is also how a migrated storage key silently comes back. The FAQ's content key was
    moved from `items` to `questions`, but the base kept shipping its default under `items`,
    so every newly-added FAQ started with content its own template could not read.
    """

    def test_every_default_settings_key_has_a_control(self):
        orphans = []
        for identifier, module, schema, _markup, defaults in _templates():
            offered = {f.get("id") for f in (schema or [])}
            for key in defaults:
                if key in offered or (identifier, key) in _KNOWN_UNEDITABLE:
                    continue
                orphans.append(f"{module} > {identifier} > {key}")
        self.assertFalse(
            orphans,
            f"{len(orphans)} shipped default(s) have no editor control, so a site owner sees "
            f"content they cannot change:\n  " + "\n  ".join(sorted(orphans)[:15])
            + "\nDeclare the field in the schema. If the value is genuinely not editable, "
            "record it in _KNOWN_UNEDITABLE with the reason.",
        )


class TestShippedLinksDoNotFourOhFour(TestCase):
    """A link we ship must not point at a page we do not ship.

    A non-demo install creates exactly ONE page — the home page — while the shipped footers,
    heroes and CTAs linked to about twenty: /docs, /careers, /api, /community,
    /products/analytics. Every one of them 404'd on a brand-new site, and because
    `default_settings` are merged at RENDER rather than copied when a section is added, that
    was the live footer on any site whose owner had not edited it.

    Shipped links are placeholder content, like the placeholder company name and the stock
    photography. A placeholder that 404s is not a placeholder, it is a broken page, so they
    are inert `#` anchors instead — the site owner points them wherever they like.

    Allowed: `#`, an in-page anchor, `/` (the home page always exists), an absolute external
    URL, and a page served by a route of the template's own module or a module it depends on —
    a shop theme's "Shop all" may point at `/shop`, because eCommerce is installed wherever the
    theme is. Anything else names a page nobody ships; `/contact` and `/about` exist only as
    demo pages, so they are not served by any route.
    """

    _ROUTE = re.compile(r"""\broute\(\s*["'](/[^"'{}?]*)["']""")

    _SERVED: dict = {}

    def _served(self, module):
        """The fixed paths routes serve in `module` and every module it depends on."""
        if module in self._SERVED:
            return self._SERVED[module]
        closure, todo = set(), [module]
        while todo:
            name = todo.pop()
            manifest = os.path.join(_MODULES, name, "manifest.yaml")
            if name in closure or not os.path.exists(manifest):
                continue
            closure.add(name)
            with open(manifest, encoding="utf-8") as fh:
                todo.extend((yaml.safe_load(fh) or {}).get("dependencies") or [])
        paths = set()
        for name in closure:
            for source in glob.glob(os.path.join(_MODULES, name, "**", "*.py"), recursive=True):
                if f"{os.sep}tests{os.sep}" in source:
                    continue
                with open(source, encoding="utf-8") as fh:
                    paths.update(self._ROUTE.findall(fh.read()))
        self._SERVED[module] = paths
        return paths

    _LINK_KEY = re.compile(r"(?:^|_)(?:url|link)$")

    def _links(self):
        for _identifier, module, schema, _markup, defaults in _templates():
            def walk(node, path):
                if isinstance(node, dict):
                    for key, value in node.items():
                        if isinstance(value, str) and self._LINK_KEY.search(key):
                            yield module, f"{module} > {path}{key}", value
                        else:
                            yield from walk(value, f"{path}{key}.")
                elif isinstance(node, list):
                    for item in node:
                        yield from walk(item, path)

            yield from walk(defaults, "")
            for field in schema or []:
                if isinstance(field.get("default"), str) and self._LINK_KEY.search(field.get("id") or ""):
                    yield module, f"{module} > schema:{field['id']}", field["default"]

    def test_no_shipped_link_points_at_a_page_we_do_not_ship(self):
        broken = [
            f"{where} = {value}"
            for module, where, value in self._links()
            if value
            and not value.startswith(("#", "/#", "http://", "https://", "mailto:", "tel:"))
            and value != "/"
            and value.split("?")[0].split("#")[0].rstrip("/") not in self._served(module)
        ]
        self.assertFalse(
            broken,
            f"{len(broken)} shipped link(s) point at a page a fresh install does not have, "
            f"so they 404 for every visitor until the owner edits them:\n  "
            + "\n  ".join(sorted(broken)[:15])
            + "\nUse '#' for placeholder links. Only add a real path once the install "
            "actually creates that page.",
        )


class TestOverlaySectionSettingsTakeEffect(TestCase):
    """Reading a setting is not using it. Three Parallax/Carousel settings were read by every
    template and still did nothing on the page:

    - Height is a `number` control, so an edited section stores `600` — printed as
      `min-height: 600`, invalid CSS the browser drops;
    - a chosen Overlay Color replaced the whole overlay, transparency included, so it went
      solid and Overlay Darkness stopped mattering;
    - Text Color was set on a wrapper, and every theme colours headings and lead text
      directly, so the heading kept the theme's (dark) colour over the dark overlay.
    """

    _IDENTIFIERS = ("parallax", "carousel")

    def _rendered(self, identifier, **overrides):
        from fullfinity.modules.website._template_macros import compile_template

        base = {}
        for ident, _module, schema, _markup, defaults in _templates():
            if ident == identifier and _module == "website":
                base = {f["id"]: f.get("default") for f in schema if f.get("id") and "default" in f}
                base.update(defaults)
        for ident, module, schema, markup, defaults in _templates():
            if ident != identifier:
                continue
            settings = dict(base)
            settings.update({f["id"]: f["default"] for f in schema if f.get("id") and "default" in f})
            settings.update(defaults)
            settings.setdefault("slides", base.get("slides"))
            settings.update(overrides)
            yield module, compile_template(markup).render(settings=settings, section_id=1, theme_variables={})

    def test_an_edited_height_is_a_css_length(self):
        for identifier in self._IDENTIFIERS:
            for module, html in self._rendered(identifier, height=637):
                self.assertIn("637px", html, f"{module} > {identifier}")
            for module, html in self._rendered(identifier, height="420px"):
                self.assertIn("420px", html, f"{module} > {identifier} (a value saved as text)")
                self.assertNotIn("420pxpx", html, f"{module} > {identifier}")

    def test_an_overlay_colour_keeps_its_darkness(self):
        for module, html in self._rendered("parallax", overlay_color="#858585", overlay_opacity=0.3):
            overlay = re.search(r'style="([^"]*background: #858585[^"]*)"', html)
            self.assertIsNotNone(overlay, f"{module} > parallax does not draw the overlay colour")
            self.assertIn("opacity: 0.3", overlay.group(1), module)

    def test_the_text_colour_reaches_the_heading(self):
        for identifier, wrapper in (("parallax", "parallax-content"), ("carousel", "carousel-content")):
            for module, html in self._rendered(identifier):
                if wrapper not in html:
                    continue  # a pack that colours its headings itself (Crisp, the house theme)
                self.assertTrue(
                    re.search(rf"\.{wrapper} :is\([^)]*h2[^)]*\) {{ color: inherit; }}", html),
                    f"{module} > {identifier}: the heading does not inherit the section's text colour",
                )
