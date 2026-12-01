# SPDX-License-Identifier: Apache-2.0
"""The theme showcase page never echoes its URL into HTML.

/website/theme-showcase/<segment> (public) put the segment into its 404 page unescaped — a
reflected script on the app's own origin, which could call the API as a signed-in administrator.

Run: ./fullfinity-server -c config.yaml test --module website -k theme_showcase_escapes
"""
from fullfinity.engine.testing import TestCase
from fullfinity.modules.website.routes.web_website import WebControllerWebsite


class TestThemeShowcaseEscapes(TestCase):
    async def test_a_script_in_the_segment_is_not_echoed(self):
        controller = WebControllerWebsite.__new__(WebControllerWebsite)
        response = await controller._render_theme_showcase(None, "<svg onload=alert(1)>")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("<svg", response.body.decode())

    async def test_a_path_is_not_a_module(self):
        controller = WebControllerWebsite.__new__(WebControllerWebsite)
        response = await controller._render_theme_showcase(None, "..")
        self.assertEqual(response.status_code, 404)
