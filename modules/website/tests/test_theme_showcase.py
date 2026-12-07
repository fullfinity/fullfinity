# SPDX-License-Identifier: Apache-2.0
"""Every theme can be looked at before it is installed — its showcase and its preview.

Both read a theme module's own files, because a theme that is not installed has no records yet.
They used to read `views/theme.json` and `templates/section_templates.json` under
`fullfinity/modules` only: no theme ships either file (themes declare YAML), and a theme kept
in another module root was never looked for. The showcase answered "No section templates
found" for every theme, and `?preview_theme=` silently showed the site unchanged.

Run: ./fullfinity-server -c config.yaml test --module website -k theme_showcase
"""

import os

from fullfinity.engine.testing import TestCase


def _theme_modules() -> list:
    from fullfinity.engine.module_registry import module_roots
    from fullfinity.modules.website._theme_files import read_theme

    found = []
    for root in module_roots():
        if not os.path.isdir(root):
            continue
        for name in sorted(os.listdir(root)):
            if read_theme(name):
                found.append(name)
    return found


class TestThemeShowcase(TestCase):
    def _controller(self):
        from fullfinity.modules.core.routes.web import WebController
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        return type(WebController)("_ComposedWeb", (WebControllerWebsite, WebController), {})()

    async def test_every_theme_is_found(self):
        themes = _theme_modules()
        self.assertIn("website_boxy_theme", themes, "the theme reader found no shipped theme")

    async def test_every_theme_renders_its_sections(self):
        controller = self._controller()
        broken = []
        for identifier in _theme_modules():
            response = await controller._render_theme_showcase(None, identifier)
            body = response.body.decode()
            if response.status_code != 200 or 'class="showcase-template"' not in body:
                broken.append(f"{identifier}: {response.status_code}")
            elif 'class="showcase-error"' in body:
                start = body.index('class="showcase-error"')
                broken.append(f"{identifier}: {body[start:start + 200]}")
        self.assertFalse(broken, f"these themes' showcases do not render: {broken}")

    async def test_an_unknown_module_is_not_found(self):
        response = await self._controller()._render_theme_showcase(None, "website")
        self.assertEqual(response.status_code, 404, "a module that is not a theme was showcased")

    async def test_preview_applies_the_themes_stylesheet(self):
        context = {}
        await self._controller()._apply_preview_theme(context, "website_boxy_theme")
        self.assertTrue(
            any("/website_boxy_theme/static/" in url for url in context.get("theme_css", [])),
            "?preview_theme= applied no stylesheet, so the preview shows the site unchanged",
        )
