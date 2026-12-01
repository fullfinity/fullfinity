# SPDX-License-Identifier: Apache-2.0
"""The two surfaces that render an arbitrary template still render it.

Compiling now has one entry point (`_template_macros.compile_template`), so a render path
cannot forget the shared macros — that used to be four separate spellings, and the prelude
reached three of them, which is why browsing the palette worked and clicking Add answered
"'video_player' is undefined".

That covers the macros. What it cannot cover is a template asking for a name its surface
never supplies, so these drive the two surfaces that take WHATEVER template they are handed —
the palette's preview card and the fragment injected on Add — across everything installed.
Both failures this pair caught were of exactly that shape.

Run with:
    ./fullfinity-server -c config.yaml test --module website -k RenderEntryPoints
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# Dynamic sections need a route's live data (a cart, a product); rendering one with static
# settings alone says nothing about the template. Same exemption the fresh-site audit makes.
_NEEDS_LIVE_DATA = {
    "ecommerce_product_details", "ecommerce_product_description", "ecommerce_product_reviews",
    "ecommerce_product_related", "ecommerce_product_recently_viewed", "ecommerce_shop_grid",
    "ecommerce_cart",
}


class TestRenderEntryPoints(TestCase):
    async def _templates(self):
        Template = get_model("WebsiteSectionTemplate")
        return [
            t for t in await Template.filter().all()
            if not t.context_provider and t.identifier not in _NEEDS_LIVE_DATA
        ]

    async def test_the_palette_preview_never_reports_an_undefined_name(self):
        """What the picker draws on every card as you browse."""
        broken = []
        for template in await self._templates():
            result = await template.render_preview()
            error = result.get("error") or ""
            if "undefined" in error:
                broken.append(f"{template.identifier}: {error}")

        self.assertEqual(
            [], sorted(broken),
            "templates whose palette preview is missing something the renderer supplies:\n  "
            + "\n  ".join(sorted(broken)),
        )

    async def test_the_added_fragment_never_reports_an_undefined_name(self):
        """What the builder injects into the canvas the moment you click Add — the path that
        shipped without the macro prelude while the other three had it."""
        broken = []
        for template in await self._templates():
            result = await template.render_fragment(settings=dict(template.default_settings or {}))
            error = result.get("error") or ""
            if "undefined" in error:
                broken.append(f"{template.identifier}: {error}")

        self.assertEqual(
            [], sorted(broken),
            "templates that fail to render when added to a page:\n  "
            + "\n  ".join(sorted(broken)),
        )
