# SPDX-License-Identifier: Apache-2.0
"""Every image a section draws is a downscaled rendition, never the upload itself.

A page-builder image setting printed as `<img src="{{ settings.image }}">` downloads the file
exactly as uploaded — a 4000px photograph for a 400px card — and nothing about the page looks
wrong. Every theme and the base sections did it (about a hundred slots), after the storefront had
been fixed for the same thing and a theme's blog list had asked for sizes that do not exist.

So this renders EVERY installed section template (a theme's, an app's, a custom module's — not
a list) with an uploaded file in every `type: image` field, repeater rows included, and fails on
any place that file is drawn without a size: an `<img>`/`<source>` `src` or `srcset`, a video
`poster`, or a CSS `url(...)` in a `style` attribute or a <style> element. A link to the file
(`href`, e.g. a gallery's "view full size") is the original on purpose and is not checked.

Fix: `{{ settings.image|image(512) }}`, or `|image(1024)` + `srcset="{{ x|image_srcset(512, 1024) }}"`
with a `sizes` describing the slot. See docs: website/images.

Run: ./fullfinity-server -c config.yaml test --module website -k section_images_sized
"""

import re
from html.parser import HTMLParser

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# The same dynamic sections the escaping audit skips: they need live records and declare no
# `context_provider` to supply them.
_DYNAMIC_WITHOUT_PROVIDER = {"ecommerce_cart", "ecommerce_product_details"}

#: An uploaded file, as the page builder stores an image pick.
_UPLOAD = "/filestore/view/987654"

_URL_IN_CSS = re.compile(r"url\(\s*['\"]?([^'\")]*)", re.I)


def _with_images(schema) -> dict:
    """An upload in every image field, two rows in every repeater."""
    settings = {}
    for entry in schema or []:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        if entry.get("type") == "repeater":
            rows = entry.get("fields") or entry.get("schema") or []
            settings[entry["id"]] = [_with_images(rows), _with_images(rows)]
        elif entry.get("type") == "image":
            settings[entry["id"]] = _UPLOAD
    return settings


def _has_image_field(schema) -> bool:
    for entry in schema or []:
        if isinstance(entry, dict) and (entry.get("type") == "image" or (
                entry.get("type") == "repeater" and _has_image_field(entry.get("fields") or entry.get("schema")))):
            return True
    return False


def _unsized(html: str) -> list:
    """Every place the upload is drawn without `s=`, described."""
    found = []

    def check(where, value):
        for url in re.split(r"[\s,]+", value or ""):
            if _UPLOAD in url and "s=" not in url.split(_UPLOAD, 1)[1]:
                found.append(where)

    class _Reader(HTMLParser):
        style = False

        def handle_starttag(self, tag, attrs):
            self.style = tag == "style"
            for name, value in attrs:
                if name in ("src", "srcset", "poster", "data-src", "data-srcset"):
                    check(f"<{tag} {name}>", value)
                elif name == "style":
                    for url in _URL_IN_CSS.findall(value or ""):
                        check(f"<{tag} style> url()", url)

        handle_startendtag = handle_starttag

        def handle_data(self, data):
            if self.style:
                for url in _URL_IN_CSS.findall(data):
                    check("<style> url()", url)

        def handle_endtag(self, tag):
            self.style = False

    _Reader(convert_charrefs=True).feed(html)
    return sorted(set(found))


class TestSectionImagesSized(TestCase):
    def _context(self):
        from datetime import datetime

        return {
            "tv": {}, "nav_items": [], "now": datetime(2026, 1, 1), "website_name": "",
            "website_logo": "", "is_authenticated": False, "user_display_name": "",
            "user_menu_items": [], "request": None,
        }

    async def test_every_section_image_is_a_rendition(self):
        from fullfinity.modules.website._settings_safety import safe_link_settings
        from fullfinity.modules.website._template_macros import compile_template

        Template = get_model("WebsiteSectionTemplate")
        templates = [
            template for template in await Template.filter().order_by("identifier ASC").all()
            if not template.context_provider and template.identifier not in _DYNAMIC_WITHOUT_PROVIDER
            and _has_image_field(template.schema)
        ]
        self.assertTrue(templates, "no section declares an image field — the audit would be vacuous")

        found, raised = [], []
        for template in templates:
            merged = {**(template.default_settings or {}), **_with_images(template.schema)}
            try:
                html = compile_template(template.template or "").render(
                    settings=safe_link_settings(template.schema, merged), section_id="image-audit",
                    **self._context()) or ""
            except Exception as exc:
                raised.append(f"{template.identifier}: {type(exc).__name__}: {exc}")
                continue
            problems = _unsized(html)
            if problems:
                await template.fetch_related("source_module")
                owner = template.source_module.identifier if template.source_module else "?"
                found.extend(f"{owner}/{template.identifier}: {where}" for where in problems)

        self.assertFalse(raised, "templates that fail to render with an image in each image field:\n  "
                         + "\n  ".join(raised[:15]))
        self.assertFalse(
            found,
            f"{len(found)} place(s) a section draws an uploaded image at full size:\n  "
            + "\n  ".join(found)
            + "\nSize it: `{{ x|image(512) }}`, or `|image(1024)` with `srcset=\"{{ x|image_srcset(512, "
            "1024) }}\"` and a `sizes` for the slot. A CSS background is `url('{{ x|image(1024) }}')`.",
        )
