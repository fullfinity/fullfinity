# SPDX-License-Identifier: Apache-2.0
"""What an editor types into a section is text — and what we print as markup is not escaped twice.

Section, header and footer templates are source out of the database, and they used to compile
without autoescaping: every heading, button label and link an editor typed was written into the
page as markup. Anyone with the website editor role could therefore put a script on a page, and
because the site shares the back office's origin it ran in the session of whoever opened the page
next — an administrator previewing it in the builder included. That made "may edit the website"
the same as "may do anything any viewer of the website may do".

The environment is autoescaped now, rich text goes through `|sanitize_html`, and the links a
schema declares (`type: url`, `type: image`) are checked for their scheme before any template
sees them (`_settings_safety`) — escaping does nothing to `href="javascript:…"`.

Two audits, over EVERY installed section and chrome template (a theme's, an app's, a custom
module's — not a list):

* `test_a_hostile_value_in_every_field_stays_text` fills every field a schema declares — repeater
  rows included — with a value that tries every way out: a tag, an attribute break, an event
  handler and a `javascript:` link. A template that prints a field as markup, or puts a field
  declared as plain text into an `href`/`src`, fails here, named.

* `test_nothing_is_escaped_twice` renders every template with its shipped defaults and fails on
  markup that came out as visible text (`&lt;div`), or an entity inside a <style>/<script>
  element, where browsers do not decode them (a font stack's quotes as `&#39;`). That is the
  other way an escaping change goes wrong, and it is just as silent.

Run: ./fullfinity-server -c config.yaml test --module website -k section_settings_escaped
"""

import re

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


# Dynamic sections that need live records and declare no `context_provider` to supply them —
# the same two `test_fresh_site_renders_content` skips, for the same reason.
_DYNAMIC_WITHOUT_PROVIDER = {"ecommerce_cart", "ecommerce_product_details"}

#: Every way out of a text position at once: a new element, a quoted-attribute break, an event
#: handler, and a link scheme that runs.
_PROBE = 'javascript:ffxprobe()"\'><ffx-probe></ffx-probe><img src=x onerror=ffxprobe()>'

_URL_ATTRS = {"href", "src", "action", "formaction", "poster", "data-src", "data-href"}


def _injected(html: str) -> list:
    """What the probe managed to become, read the way a browser reads the page.

    Parsed, not pattern-matched: an escaped probe still contains the TEXT `onerror=ffxprobe()`,
    and so does an attribute value it was safely quoted into. Only a real element or a real
    attribute counts.
    """
    from html.parser import HTMLParser

    found = []

    class _Reader(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag == "ffx-probe":
                found.append("prints a setting as markup")
            for name, value in attrs:
                value = (value or "").strip().lower()
                if name.startswith("on") and "ffxprobe" in value:
                    found.append(f"lets a setting add an event handler (`{name}` on <{tag}>)")
                if name in _URL_ATTRS and value.startswith("javascript:"):
                    found.append(
                        f"puts a setting into `{name}` on <{tag}> that its schema does not declare "
                        "`type: url` (or `image`), so its scheme is never checked"
                    )

        handle_startendtag = handle_starttag

    _Reader(convert_charrefs=True).feed(html)
    return sorted(set(found))


#: Markup that came out as text — a tag the template meant, escaped.
_ESCAPED_TAG = re.compile(r"&lt;/?(?:[a-z][a-z0-9]*)(?:\s|&gt;|/)", re.I)
#: Entities a browser does NOT decode inside these elements.
_RAW_TEXT_ELEMENT = re.compile(r"<(style|script)\b([^>]*)>(.*?)</\1>", re.I | re.S)
_ENTITY = re.compile(r"&(?:#39|#34|quot|lt|gt|amp);")

_NUMERIC = {"number", "range"}
_BOOLEAN = {"switch", "checkbox"}
_CHOICE = {"select", "font", "color", "icon", "header", "crm_field"}


def _hostile(schema) -> dict:
    """A value for every declared field that a template might print."""
    settings = {}
    for entry in schema or []:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        kind = entry.get("type")
        if kind == "repeater":
            rows = entry.get("fields") or entry.get("schema") or []
            settings[entry["id"]] = [_hostile(rows), _hostile(rows)]
        elif kind in _BOOLEAN:
            settings[entry["id"]] = True
        elif kind in _NUMERIC or kind in _CHOICE:
            # A value the template branches on rather than prints; keep what it ships with.
            if "default" in entry:
                settings[entry["id"]] = entry["default"]
        else:
            settings[entry["id"]] = _PROBE
    return settings


class TestSectionSettingsEscaped(TestCase):
    async def _templates(self):
        Template = get_model("WebsiteSectionTemplate")
        return [
            template
            for template in await Template.filter().order_by("identifier ASC").all()
            if not template.context_provider and template.identifier not in _DYNAMIC_WITHOUT_PROVIDER
        ]

    def _context(self):
        """The chrome context a fresh site renders with (see test_fresh_site_renders_content)."""
        from datetime import datetime

        return {
            "tv": {},
            "nav_items": [],
            "now": datetime(2026, 1, 1),
            "website_name": "",
            "website_logo": "",
            "is_authenticated": False,
            "user_display_name": "",
            "user_menu_items": [],
            "request": None,
        }

    def _render(self, template, settings):
        from fullfinity.modules.website._settings_safety import safe_link_settings
        from fullfinity.modules.website._template_macros import compile_template

        # The production composition, minus the database: shipped defaults under the page's
        # own values, then the link check every render path applies.
        merged = {**(template.default_settings or {}), **settings}
        return compile_template(template.template or "").render(
            settings=safe_link_settings(template.schema, merged),
            section_id="escape-audit",
            **self._context(),
        )

    async def test_a_hostile_value_in_every_field_stays_text(self):
        templates = await self._templates()
        self.assertTrue(templates, "no section templates installed — audit would be vacuous")

        found, raised = [], []
        for template in templates:
            try:
                html = self._render(template, _hostile(template.schema)) or ""
            except Exception as exc:
                raised.append(f"{template.identifier}: {type(exc).__name__}: {exc}")
                continue
            found.extend(f"{template.identifier}: {problem}" for problem in _injected(html))

        self.assertFalse(
            raised,
            f"{len(raised)} template(s) fail to render with ordinary text in their fields:\n  "
            + "\n  ".join(sorted(raised)[:15]),
        )
        self.assertFalse(
            found,
            f"{len(found)} way(s) a website editor's text becomes script:\n  "
            + "\n  ".join(sorted(found)[:30])
            + "\nPrint a setting as `{{ settings.x }}` (escaped). Rich text is "
            "`{{ settings.x | sanitize_html }}`, never `| safe`; multi-line text is `| nl2br`. "
            "A field used as a link or image is declared `type: url` / `type: image`.",
        )

    async def test_nothing_is_escaped_twice(self):
        templates = await self._templates()
        found = []
        for template in templates:
            try:
                html = self._render(template, {}) or ""
            except Exception:
                continue  # reported by the fresh-site audit
            tag = _ESCAPED_TAG.search(html)
            if tag:
                start = max(tag.start() - 40, 0)
                found.append(f"{template.identifier}: markup shown as text: …{html[start:tag.end() + 30]}…")
            for match in _RAW_TEXT_ELEMENT.finditer(html):
                if "src=" in match.group(2):
                    continue
                entity = _ENTITY.search(match.group(3))
                if entity:
                    body = match.group(3)
                    found.append(
                        f"{template.identifier}: entity inside <{match.group(1)}>, which the "
                        f"browser does not decode: …{body[max(entity.start() - 40, 0):entity.end() + 20]}…"
                    )
        self.assertFalse(
            found,
            f"{len(found)} place(s) where the escaping is applied twice:\n  "
            + "\n  ".join(sorted(found)[:30])
            + "\nPre-rendered HTML is passed as Markup (or printed `| safe` when the server "
            "built it); a value inside <style> is `| css_value`, inside <script> `| tojson`.",
        )

    async def test_a_link_that_would_run_is_emptied_in_every_layer(self):
        """The scheme check runs on the merged settings, so a stored value, a draft and a
        repeater row are all covered — and a safe link is left exactly as it was."""
        from fullfinity.modules.website._settings_safety import safe_link_settings

        schema = [
            {"id": "button_link", "type": "url"},
            {"id": "image", "type": "image"},
            {"id": "heading", "type": "text"},
            {"id": "slides", "type": "repeater", "fields": [{"id": "url", "type": "url"}]},
        ]
        cleaned = safe_link_settings(schema, {
            "button_link": " JavaScript:alert(1)",
            "image": "data:image/png;base64,AAAA",
            "heading": "JavaScript: the good parts",
            "slides": [{"url": "vbscript:x"}, {"url": "/contact"}],
        })
        self.assertEqual(cleaned["button_link"], "")
        self.assertEqual(cleaned["image"], "data:image/png;base64,AAAA")
        self.assertEqual(cleaned["heading"], "JavaScript: the good parts")
        self.assertEqual([row["url"] for row in cleaned["slides"]], ["", "/contact"])


class _Req:
    def __init__(self, path="/no-such-page", **params):
        self.query_params = params
        self.headers = {}
        self.url = type("_Url", (), {"path": path})()
        self.cookies = {}


class TestWholePageEscaped(TestCase):
    """The shell, header, footer and sections together — a real page, through the composed
    controller. The site name is printed by all of them (title, brand, JSON-LD, footer)."""

    def _controller(self):
        # The same composition test_themed_not_found builds, for the same reason.
        from fullfinity.engine.controller import compose_controllers_for_db
        from fullfinity.engine.module_registry import get_installed_modules

        db = self.env.db_name
        composed = compose_controllers_for_db(db, set(get_installed_modules(db) or [])).get("web")
        if composed is None or not hasattr(composed, "render_not_found"):
            from fullfinity.modules.core.routes.web import WebController
            from fullfinity.modules.website.routes.web_website import WebControllerWebsite

            composed = type(WebController)("_ComposedWeb", (WebControllerWebsite, WebController), {})
        return composed()

    async def test_a_site_name_is_text_everywhere_it_is_printed(self):
        Website = get_model("Website")
        site = await Website.filter(is_default__eq=True).first() or await Website.filter().first()
        if not site:
            self.skipTest("no website is installed")
        await site.update(name="Acme " + _PROBE)

        html = await self._controller().render_not_found(_Req(website=site.identifier))
        html = html.body.decode() if hasattr(html, "body") else str(html)

        self.assertEqual(_injected(html), [], "the site name was written into the page as markup")
        self.assertIn("Acme", html, "the site name is not on the page at all")

        doubled = [m.group(0) for m in _ESCAPED_TAG.finditer(html)
                   if not re.match(r"&lt;/?(ffx-probe|img)\b", m.group(0), re.I)]
        self.assertEqual(doubled, [], "markup the page built itself came out as visible text")
        for match in _RAW_TEXT_ELEMENT.finditer(html):
            if "src=" in match.group(2) or "ffxprobe" in match.group(3):
                continue
            self.assertIsNone(
                _ENTITY.search(match.group(3)),
                f"an entity inside <{match.group(1)}>, which the browser does not decode: "
                f"{match.group(3)[:200]}",
            )
