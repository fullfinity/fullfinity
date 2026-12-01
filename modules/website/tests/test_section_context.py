# SPDX-License-Identifier: Apache-2.0
"""
A DYNAMIC section template declares a ``context_provider`` ("module.path:function") that
builds the runtime render context its template needs (a product grid's catalog, a cart, …).
``WebsitePageSection.render_preview`` resolves it and merges the result, so the page builder
can render/re-render the section in place with real data — the same preview path a static
section uses. This covers that mechanism generically (no ecommerce data required).

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module website -k section_context
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


async def _probe_context(website):
    """Test provider — referenced by context_provider as this module:fn."""
    return {"probe_value": "ZZPROBECTX", "items": [1, 2, 3]}


class TestSectionContextProvider(TestCase):
    async def _company(self):
        return await get_model("Company").filter().first()

    async def test_provider_context_merged_into_preview(self):
        WST = get_model("WebsiteSectionTemplate")
        WPS = get_model("WebsitePageSection")
        WebPage = get_model("WebPage")
        Website = get_model("Website")

        company = await self._company()
        if not company:
            self.skipTest("no company fixture")

        website = await Website.create(name="Ctx Site", code="ctx-site", company=company)
        await WST.create(
            identifier="test_dynamic_section",
            name="Test Dynamic",
            template="<div>val={{ probe_value }} n={{ items|length }} label={{ settings.get('label','') }}</div>",
            context_provider="fullfinity.modules.website.tests.test_section_context:_probe_context",
            schema=[{"type": "text", "id": "label", "label": "Label"}],
        )
        page = (await WebPage.create(name="Ctx Page", slug="ctx-page", website=website.id))[0]
        section = await WPS.create_from_template(
            template_identifier="test_dynamic_section", page_id=page.id, order=1
        )
        if isinstance(section, (list, tuple)):
            section = section[0]

        res = await section.render_preview({"label": "HELLO"})
        html = res.get("html", "")
        self.assertIsNone(res.get("error"), msg=f"render error: {res.get('error')}")
        # Provider-supplied context is present…
        self.assertIn("ZZPROBECTX", html)
        self.assertIn("n=3", html)
        # …alongside the section's own settings.
        self.assertIn("label=HELLO", html)

    async def test_static_section_without_provider_still_renders(self):
        # A section template with no context_provider must render normally (regression guard).
        WST = get_model("WebsiteSectionTemplate")
        WPS = get_model("WebsitePageSection")
        WebPage = get_model("WebPage")
        Website = get_model("Website")

        company = await self._company()
        if not company:
            self.skipTest("no company fixture")

        website = await Website.create(name="Static Site", code="static-site", company=company)
        await WST.create(
            identifier="test_static_section",
            name="Test Static",
            template="<p>{{ settings.get('heading', 'none') }}</p>",
            schema=[{"type": "text", "id": "heading", "label": "Heading"}],
        )
        page = (await WebPage.create(name="Static Page", slug="static-page", website=website.id))[0]
        section = await WPS.create_from_template(
            template_identifier="test_static_section", page_id=page.id, order=1
        )
        if isinstance(section, (list, tuple)):
            section = section[0]

        res = await section.render_preview({"heading": "STATICHEAD"})
        self.assertIsNone(res.get("error"))
        self.assertIn("STATICHEAD", res.get("html", ""))
