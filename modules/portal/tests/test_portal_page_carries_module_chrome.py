# SPDX-License-Identifier: Apache-2.0
"""The portal page must carry what every other public page carries.

Reported: the shop's cart and wishlist icons appear in the portal header — they are
contributed to the shared `navbar-actions` block, so they render on any page with site
chrome — but on the portal they rendered UNSTYLED: the wishlist in default link blue and
the cart inside the browser's default button border, while the same two icons on /shop
looked right.

Both halves of the cause were the same mistake, made twice: the portal held a private copy
of work the shared controller already does.

  * it fetched the RAW `web_base_template` WebBlock instead of core's `get_base_template()`,
    which composes the block with every module's extension — and ecommerce's extension of
    that block IS the `<link rel="stylesheet" href="…/ecommerce.css">`;
  * it built its own render context instead of calling `_build_render_context`, which is
    where a module contributes assets (and where the theme, navigation, chosen header and
    footer and the site's languages come from).

So the portal received a module's behaviour (its island hydrated, because per-module JS is
discovered by a mechanism the portal DID use) with none of its styling. This renders the
real page and asserts the stylesheet is on it.

Run: ./fullfinity-server -c config.yaml test --module portal -k carries_module_chrome
"""

from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.routes.web import WebController, get_base_template
from fullfinity.modules.portal.routes.portal import PortalController


def _portal_context():
    """The shape `portal_home` hands the renderer — an empty portal, which is enough for
    the chrome under test and keeps this independent of which document types are installed."""
    return {
        "documents": [],
        "user": None,
        "contact": None,
        "is_portal_user": False,
        "portal_documents": {},
        "current_template": None,
    }


class _Req:
    def __init__(self, path="/portal"):
        self.query_params = {}
        self.cookies = {}
        self.headers = {}
        self.url = type("_Url", (), {"path": path})()


class TestThePortalCarriesModuleChrome(TestCase):
    """Driven with ecommerce installed, because a module that contributes nothing to the
    shared shell would make every assertion here vacuously true."""

    requires_modules = ["ecommerce"]

    def _controller(self):
        """The controller composed the way the router composes it for a request.

        Portal declares `__inherit__ = "web"`, so at runtime it is one class with the website
        and ecommerce fragments — which is exactly why `self._build_render_context` reaches
        their contributions. The per-database composition is not built for a test database,
        so the same stack is assembled here.
        """
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        class _ComposedWeb(PortalController, WebControllerWebsite, WebController):
            pass

        return _ComposedWeb()

    async def test_the_composed_base_template_carries_the_module_stylesheet(self):
        """The half the portal used to skip by reading the raw block."""
        composed = await get_base_template()

        self.assertIn(
            "/ecommerce/static/src/css/ecommerce.css",
            composed,
            "ecommerce's extension of web_base_template is missing from the composed "
            "template — this test can no longer tell a fixed portal from a broken one",
        )

    async def test_the_portal_page_links_it(self):
        controller = self._controller()
        request = _Req()

        html = await controller._render_portal_page(request, "portal_home", _portal_context())
        body = html if isinstance(html, str) else getattr(html, "body", b"").decode()

        self.assertIn(
            "/ecommerce/static/src/css/ecommerce.css",
            body,
            "the portal page carries a module's markup (the cart and wishlist icons in the "
            "header) without the stylesheet that styles it — the reported defect",
        )

    async def test_the_page_still_renders_its_own_chrome(self):
        """The refactor must not cost the portal what it already had."""
        controller = self._controller()

        html = await controller._render_portal_page(_Req(), "portal_home", _portal_context())
        body = html if isinstance(html, str) else getattr(html, "body", b"").decode()

        self.assertIn("ff-surface-portal", body, "the portal stopped identifying its surface")
        self.assertIn("noindex", body, "portal pages must never be indexed")


class TestOnlyThePortalCarriesTheAttribution(TestCase):
    """Who gets stamped, decided on RENDERED pages of both surfaces.

    The portal is our product UI shown to the customer's clients and carries the free-edition
    stamp; their website is their own brand and never does. Both are served by one composed
    class, which is why the old class-attribute opt-in answered for both at once — with the
    portal installed, a free-edition customer's website footer carried our branding.

    Driven with the licence forced UNLICENSED, because the suite runs under the dev licence
    bypass: with it licensed, neither surface stamps and the test would pass on a bug.
    """

    # Both surfaces have to exist to compare them: website for the customer's own page,
    # ecommerce because it is what contributes chrome to the portal.
    requires_modules = ["ecommerce"]

    def _controller(self):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        class _ComposedWeb(PortalController, WebControllerWebsite, WebController):
            pass

        return _ComposedWeb()

    async def _unlicensed(self, coro_factory):
        import fullfinity.engine.licensing as licensing

        original = licensing._validate_config

        async def _false(env):
            return False

        licensing._validate_config = _false
        try:
            return await coro_factory()
        finally:
            licensing._validate_config = original

    async def test_the_portal_page_carries_it(self):
        controller = self._controller()

        body = await self._unlicensed(
            lambda: controller._render_portal_page(_Req(), "portal_home", _portal_context())
        )
        body = body if isinstance(body, str) else getattr(body, "body", b"").decode()

        self.assertIn(
            "Powered by",
            body,
            "the portal stopped carrying the free-edition attribution on an unlicensed "
            "install — the one surface that is meant to",
        )

    async def test_a_website_page_does_not(self):
        controller = self._controller()
        request = _Req(path="/")
        controller._current_request = request
        page = controller._create_dynamic_page(name="A Website Page")
        request_context = await controller._get_request_context(request, "")

        context = await self._unlicensed(
            lambda: controller._build_render_context(page, [], request_context)
        )

        self.assertFalse(
            context.get("show_attribution"),
            "a website page carried our branding. It is the CUSTOMER's own brand and their "
            "SEO surface; the portal being installed must not put our name in their footer",
        )


class TestThePortalCarriesTheWayBackToTheApp(TestCase):
    """An internal user on the portal must be able to get back into the app.

    Reported: the website's floating toolbar (App / Edit / Publish …) never appeared on
    portal pages. The portal builds the toolbar's data — it reuses the shared render
    context — but the `<script>` carrying it was spliced into the HTML by the website
    page render alone, and the portal draws the shell through its own render. So the data
    was built and then dropped, with nothing raised. The shell now emits it (website's
    extension of `web_base_template`), and the account menu carries "Go to Workspace" as well.
    """

    requires_modules = ["website"]

    def _controller(self):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        class _ComposedWeb(PortalController, WebControllerWebsite, WebController):
            pass

        return _ComposedWeb()

    async def _render(self):
        # A staff member browsing the portal — the person the toolbar and the menu entry
        # exist for. The suite otherwise runs with no user at all.
        self.act_as(await self.role_user("core_internal"))
        html = await self._controller()._render_portal_page(_Req(), "portal_home", _portal_context())
        return html if isinstance(html, str) else getattr(html, "body", b"").decode()

    async def test_the_shell_emits_the_toolbar_data(self):
        self.assertIn(
            "window.__ffToolbarData",
            await get_base_template(),
            "website's extension of web_base_template no longer emits the toolbar data — "
            "every surface but the website's own page render loses the toolbar",
        )

    async def test_an_internal_user_gets_the_toolbar_on_the_portal(self):
        body = await self._render()
        self.assertIn("core_internal", await self._controller()._group_names(), "the test user must be internal")

        self.assertIn(
            "window.__ffToolbarData",
            body,
            "the portal page dropped the internal user's toolbar — the reported defect",
        )
        # The portal has no website content behind it, so there is nothing to make a new one of.
        self.assertIn('"createType": null', body, "the portal offered a New button")

    async def test_the_account_menu_links_to_the_app(self):
        body = await self._render()

        self.assertIn('href="/app"', body, "the account menu has no way back to the app")
        self.assertIn("Go to Workspace", body)


class TestAPortalPageCarriesItsExtensions(TestCase):
    """A module extending a portal PAGE (not the shell) is drawn on it.

    The page's own block was read raw: an extension (`inherited_block` pointing at a portal page)
    passed validation on save and was then never applied — the same mistake the shell had, one
    level down, and just as silent. Rendering now goes through the one composer.
    """

    requires_modules = ["ecommerce"]

    async def test_an_extension_of_the_home_page_is_rendered(self):
        from fullfinity.engine.base import get_model
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        base = await get_model("WebBlock").filter(identifier="portal_home").first()
        await get_model("WebBlock").create(
            identifier="test_portal_home_extension", name="Test extension", inherited_block=base.id,
            module="portal", default_settings={},
            content='{% add after="[data-anchor=portal_welcome]" %}'
                    '<div data-anchor="test_extension_marker">EXTENSION-DRAWN</div>{% endadd %}')

        class _ComposedWeb(PortalController, WebControllerWebsite, WebController):
            pass

        response = await _ComposedWeb()._render_portal_page(_Req(), "portal_home", _portal_context())
        self.assertIn("EXTENSION-DRAWN", response.body.decode())
