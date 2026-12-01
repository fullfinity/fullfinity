# SPDX-License-Identifier: Apache-2.0
"""Every template must produce real content on a site nobody has configured yet.

This is the state no test covered and every theme was authored against its opposite: each
one was eyeballed on a site that already had content, so "renders" and "renders something
worth looking at" were never distinguished. A whole run of defects shares that shape, and
every one of them was found by a person looking at a screenshot rather than by a test:

  * a footer style called "Columns" that shipped zero columns
  * a font setting whose variable no stylesheet read
  * a gutter and a radius scale read by one theme each

None of them failed. They rendered a heading, a rule, and nothing else — indistinguishable
from a broken template, and invisible to any check that only asks "did this raise?".

So this audit renders every section and chrome template with EMPTY settings — a fresh
install, before anyone opens the editor — and asserts each produces content: real text, or a
structural element that is meaningful while empty (a form, a gallery slot). A template that
comes out as an empty shell fails, and the failure names it.

Run: ./fullfinity-server -c config.yaml test --module website -k fresh_site
"""

import re

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# Markup that carries meaning even with no settings: an input a visitor fills, an embedded
# map, a slot a section fills at render time from live records rather than from settings.
_STRUCTURAL = re.compile(
    r"<(input|textarea|select|button|form|iframe|video|svg|img|table)\b", re.I
)
# An icon-font glyph is visible content with no text node — `<i class="bi bi-shield-check">`
# is what the trust-badge strip renders in its default "logos only" layout. Matched on the
# icon class rather than the bare tag so `<i>` used for emphasis does not count as content.
_ICON = re.compile(r"<i\b[^>]*\bclass=\"[^\"]*\b(bi|fa|icon)[- ]", re.I)
# Sections whose entire purpose is to be blank — spacing and rules have no content by design.
_BY_DESIGN_EMPTY = {"spacer_divider", "spacer", "divider", "html_embed", "custom_html"}

# Dynamic sections that need runtime records but do NOT declare a `context_provider`.
#
# That omission is a real gap, not a test concern: the page builder's preview calls the
# provider to render a section in place, so with none declared these two render against a
# minimal context and raise on the first name they read ('website', 'product'). Their
# sibling `ecommerce_shop_grid` declares one and previews correctly.
#
# Listed by name rather than widening the context_provider skip below, so writing the two
# missing providers makes this list shrink to nothing instead of hiding the gap forever.
_DYNAMIC_WITHOUT_PROVIDER = {"ecommerce_cart", "ecommerce_product_details"}


def _visible_text(html: str) -> str:
    """Text a visitor would actually see: script, style and markup stripped."""
    html = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html)
    return re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", html)).strip()


class TestFreshSiteRendersContent(TestCase):
    async def _templates(self):
        # The product's templates: a site built in `custom/` seeds its own content beside its
        # theme, so "renders something before anyone configures it" is not its contract.
        from fullfinity.modules.website.tests._shipped import shipped_section_templates

        return await shipped_section_templates()

    def _fresh_context(self) -> dict:
        """A site nobody has touched: chrome context present, every value empty.

        `tv` is the theme's variable map and is always supplied in production — templates
        read `tv.primary or '#hex'` for their fallbacks — so an empty dict is what "no theme
        configured" looks like, not a missing name.
        """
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

    async def test_no_template_renders_as_an_empty_shell(self):
        from fullfinity.modules.website._template_macros import compile_template

        templates = await self._templates()
        self.assertTrue(templates, "no section templates installed — audit would be vacuous")

        context = self._fresh_context()
        empty, raised = [], []
        for template in templates:
            if template.identifier in _BY_DESIGN_EMPTY:
                continue
            # A DYNAMIC section is not a function of its settings: it declares a
            # `context_provider` that supplies live records (the cart, a product, a
            # price range) at render time, and the route calls it. Rendering one with
            # only the static chrome context asks it to read names nobody supplied, so
            # the failure says nothing about the template. This audit is about sections
            # that SHOULD stand up on an unconfigured site.
            #
            # These only appear once a module that ships them is installed, which is why
            # a website-only run never saw them and a full-suite run failed on three.
            if template.context_provider or template.identifier in _DYNAMIC_WITHOUT_PROVIDER:
                continue
            label = f"{template.identifier}"
            try:
                # The one compiler every render path uses, so this audit cannot pass while
                # a real screen fails — which it did when the two were separate.
                compiled = compile_template(template.template or "")
                # A template's own declared defaults are part of a fresh install; what is
                # absent is anything a PERSON would have configured.
                html = compiled.render(
                    settings=dict(template.default_settings or {}),
                    section_id="fresh-site-audit",
                    **context,
                )
            except Exception as exc:
                raised.append(f"{label}: {type(exc).__name__}: {exc}")
                continue
            markup = html or ""
            if _visible_text(html) or _STRUCTURAL.search(markup) or _ICON.search(markup):
                continue
            empty.append(label)

        self.assertFalse(
            raised,
            f"{len(raised)} template(s) fail to render at all on an unconfigured site:\n  "
            + "\n  ".join(sorted(raised)[:15]),
        )
        self.assertFalse(
            empty,
            f"{len(empty)} template(s) render nothing on a site nobody has configured yet, "
            f"which a visitor cannot tell apart from a broken template:\n  "
            + "\n  ".join(sorted(empty)[:20])
            + "\nResolve a sensible default at the consumption site (as the footer falls "
            "back to the site's own navigation), or ship one in the template's "
            "default_settings. If the template is meant to be blank, add it to "
            "_BY_DESIGN_EMPTY with a reason.",
        )
