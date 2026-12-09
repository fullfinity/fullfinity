# SPDX-License-Identifier: Apache-2.0
"""A portal page the visitor cannot open stays inside the portal.

A customer following a link to another account's record (or one since removed) used to get the
API's JSON error body printed in the browser. Under /portal they now get "This page isn't
available" in the portal's own frame — its header, its menu, a link home — with status 404,
whether or not the website app is installed. This suite installs portal without website, so
the frame drawn here is the portal's own.

Run: ./fullfinity-server -c config.yaml test --module portal -k not_available_page
"""
import fullfinity.engine.web_page as web_page
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.routes.web import WebController
from fullfinity.modules.portal.routes.portal import PortalController


class _Url:
    def __init__(self, path):
        self.path = path


class _Req:
    def __init__(self, path="/portal/servers/3"):
        self.query_params = {}
        self.cookies = {}
        self.headers = {}
        self.url = _Url(path)
        self.method = "GET"


class _ComposedPortal(PortalController, WebController):
    """Portal over the core web controller and nothing else — no website fragment."""


def _body(response):
    return response.body.decode()


class TestPortalNotAvailablePage(TestCase):
    async def test_it_is_drawn_in_the_portal_frame(self):
        self.act_as(await self.ensure_admin_user())   # signed in: the menu and the link home
        response = await _ComposedPortal().render_not_available(_Req())

        self.assertEqual(response.status_code, 404)
        html = _body(response)
        self.assertIn("This page isn&#39;t available", html.replace("'", "&#39;"))
        self.assertIn('data-anchor="portal_page"', html, "not drawn inside the portal layout")
        self.assertIn('data-anchor="portal_nav"', html, "the signed-in visitor lost the portal menu")
        self.assertIn('data-anchor="portal_not_available_home"', html, "no way back to the portal home")
        self.assertNotIn('"error"', html)

    async def test_the_chooser_picks_the_portal_page_under_portal(self):
        real = web_page._get_web_controller
        async def composed(request):
            return _ComposedPortal()
        web_page._get_web_controller = composed
        try:
            portal = await web_page.render_not_found_page(_Req("/portal/servers/3"))
            elsewhere = await web_page.render_not_found_page(_Req("/blog/no-such-post"))
        finally:
            web_page._get_web_controller = real

        self.assertEqual(portal.status_code, 404)
        self.assertIn('data-anchor="portal_page"', _body(portal))
        # Outside the portal the portal never answers: no website here, so the standalone page.
        self.assertEqual(elsewhere.status_code, 404)
        self.assertNotIn('data-anchor="portal_page"', _body(elsewhere))
