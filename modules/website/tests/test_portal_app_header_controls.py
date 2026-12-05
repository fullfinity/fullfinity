# SPDX-License-Identifier: Apache-2.0
"""The customer portal's App header shows the SITE header's brand and controls, not copies.

The portal used to draw its own logo, its own mode switch (a boxed half-circle) and its own
account menu (a lettered avatar), so the two bars showed two different controls for one thing.
The website module now answers `portal_header_chrome` from `_chrome_macros.jinja`, so there is
one definition of each.

Run: ./fullfinity-server -c config.yaml test --module website -k portal_app_header
"""

from fullfinity.engine.testing import TestCase


class TestPortalAppHeaderControls(TestCase):
    def _context(self, **extra):
        context = {
            "supports_dark_mode": True,
            "_website_id": 7,
            "_languages": [{"code": "en", "name": "English"}, {"code": "fr", "name": "Français"}],
            "_language": "en",
            "user_display_name": "Dana Reyes",
            "user_menu_items": [{"label": "My Account", "url": "/portal", "icon": "bi bi-grid"}],
            "portal_signed_in": True,
            # Present on every page: none of it may reach the app header.
            "nav_items": [{"label": "Pricing", "url": "/pricing"}],
            "navbar_actions": [{"label": "Cart", "url": "/shop/cart", "icon": "ShoppingCart"}],
        }
        context.update(extra)
        return context

    async def _chrome(self, **extra):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        return await WebControllerWebsite().portal_header_chrome(self._context(**extra))

    async def _controls(self, **extra):
        return str((await self._chrome(**extra))["controls"])

    async def test_the_site_headers_mode_switch_language_and_account_menu(self):
        html = await self._controls()
        self.assertIn('data-component="ThemeToggle"', html)
        self.assertIn('class="theme-icon-light"', html, "not the site header's sun/moon switch")
        self.assertIn('data-component="LanguageSelector"', html)
        self.assertIn("bi-person-circle", html)
        self.assertIn("Dana Reyes", html)
        self.assertIn('href="/portal"', html)
        self.assertIn('href="/web/logout"', html)

    async def test_the_account_menu_is_a_dropdown_at_every_width(self):
        """The app header is one bar at every width: the narrow half of `chrome_auth` lists the
        account rows for a hamburger panel, and here those rows would spill across the bar."""
        html = await self._controls()
        self.assertNotIn("d-lg-none", html)
        self.assertNotIn("d-none d-lg-block", html,
                         "the account dropdown is hidden on a phone, leaving no way to log out")
        self.assertIn("dropdown-menu", html)

    async def test_no_site_navigation_or_actions(self):
        html = await self._controls()
        self.assertNotIn("Pricing", html)
        self.assertNotIn("/shop/cart", html)

    async def test_a_visitor_by_link_gets_sign_in_not_an_account(self):
        html = await self._controls(portal_signed_in=False)
        self.assertNotIn("bi-person-circle", html)
        self.assertIn("Sign in", html)

    async def test_the_brand_is_the_site_headers_and_leads_back_to_the_site(self):
        """The logo is the App header's way back to the website, as it is in the site header."""
        brand = str((await self._chrome(brand_name="Clearview Studio"))["brand"])
        self.assertIn('class="navbar-brand', brand, "not the site header's brand")
        self.assertIn('href="/"', brand)
        self.assertIn("Clearview Studio", brand)

    async def test_a_logo_with_a_dark_twin_is_drawn_as_the_site_draws_it(self):
        brand = str((await self._chrome(brand_name="Clearview", website_logo=11,
                                        website_logo_dark=12))["brand"])
        self.assertIn("brand-logo-light", brand)
        self.assertIn("brand-logo-dark", brand)
