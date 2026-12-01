# SPDX-License-Identifier: Apache-2.0
"""A site's Dark Mode Logo reaches every shipped header, and the shell is what swaps it.

A website had one logo, so a dark-mode theme drew a dark wordmark on a near-black bar for every
visitor in dark mode. Nothing raised — the brand was simply unreadable. The header now emits
both images when a dark one is set and the shell's stylesheet shows one per `data-theme`; with
none set the single logo serves both schemes, exactly as before.

Run: ./fullfinity-server -c config.yaml test --module website -k brand_logo
"""
import re
from pathlib import Path

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

SHELL = (Path(__file__).resolve().parents[2] / "core" / "templates" / "web_base_template.jinja")


def _imgs(html: str) -> list[str]:
    return re.findall(r"<img\b[^>]*>", re.sub(r"<style\b.*?</style>", "", html, flags=re.S))


class TestBrandLogoFollowsColorScheme(TestCase):
    async def _headers(self):
        Template = get_model("WebsiteSectionTemplate")
        # The base module's own copies: each installed theme ships its own under the same
        # identifier, and those are tested by the theme that owns them.
        headers = await Template.filter(
            identifier__in=["header_classic", "header_centered", "header_transparent",
                            "header_drawer", "header_contact"],
            source_module__identifier="website").all()
        self.assertEqual(len(headers), 5, "a shipped header is not installed")
        return headers

    def _render(self, header, **context) -> str:
        from fullfinity.modules.website._template_macros import compile_template
        from fullfinity.modules.website.routes.web_website import resolve_chrome_settings

        base = {
            "nav_items": [], "is_authenticated": False, "user_display_name": "",
            "user_menu_items": [], "website_name": "Ace Plumbing", "brand_name": "Ace Plumbing",
            "website_logo": "", "website_logo_dark": "", "company_logo": "",
            "company_phone": "", "navbar_actions": [],
        }
        base.update(context)
        return compile_template(header.template).render(
            settings=resolve_chrome_settings(header, {}, None), section_id="global-header", **base)

    async def test_a_dark_logo_is_emitted_beside_the_light_one(self):
        for header in await self._headers():
            imgs = _imgs(self._render(header, website_logo="/l.png", website_logo_dark="/d.png"))
            light = [i for i in imgs if 'src="/l.png"' in i]
            dark = [i for i in imgs if 'src="/d.png"' in i]
            self.assertEqual(len(light), 1, f"{header.identifier}: the light logo is not drawn once")
            self.assertEqual(len(dark), 1, f"{header.identifier}: the dark-mode logo never reaches it")
            self.assertIn("brand-logo-light", light[0], header.identifier)
            self.assertIn("brand-logo-dark", dark[0], header.identifier)

    async def test_without_a_dark_logo_one_image_serves_both_schemes(self):
        for header in await self._headers():
            imgs = _imgs(self._render(header, website_logo="/l.png"))
            self.assertEqual(len(imgs), 1, header.identifier)
            # Marked light-only, it would be hidden in dark mode with nothing in its place.
            self.assertNotIn("brand-logo-light", imgs[0], header.identifier)

    async def test_the_company_logo_pairs_with_the_dark_one_too(self):
        header = (await self._headers())[0]
        imgs = _imgs(self._render(header, company_logo="/c.png", website_logo_dark="/d.png"))
        self.assertEqual(sorted(re.search(r'src="([^"]+)"', i).group(1) for i in imgs),
                         ["/c.png", "/d.png"])

    def test_the_shell_swaps_the_pair_by_color_scheme(self):
        css = SHELL.read_text()
        for rule in (r'\.brand-logo-dark\s*\{\s*display:\s*none',
                     r':root\[data-theme="dark"\]\s*\.brand-logo-light\s*\{\s*display:\s*none',
                     r':root\[data-theme="dark"\]\s*\.brand-logo-dark\s*\{\s*display:\s*inline'):
            self.assertTrue(re.search(rule, css), "the header emits a logo pair the shell never swaps — "
                             "both would show, or the dark one never would")
