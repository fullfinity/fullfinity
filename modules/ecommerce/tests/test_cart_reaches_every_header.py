# SPDX-License-Identifier: Apache-2.0
"""A shop whose cart cannot be reached is not a shop.

The cart button was contributed to the base template's built-in navigation bar. That bar is
the FALLBACK — it renders only for a site that has chosen no header style — so the moment a
site picked one of the four (which every real site does, and the theme installer does for
them), the contribution landed in a branch that never renders and the button vanished. The
storefront still had a Shop menu, product pages and an Add to Cart button, and no way to
open the cart it filled.

Nothing caught it because every check was per-surface: the base template contained the
anchor, the header templates each rendered, and no test ever asked the one question that
matters — does the button a module contributes actually appear in the header this site
draws?

So this renders each shipped header style the way the site does and asserts the cart is in
it. A fifth header added later is picked up automatically: the list comes from the installed
templates, not from a literal in here.

Run: ./fullfinity-server -c config.yaml test --module ecommerce -k cart_reaches
"""

from html.parser import HTMLParser

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


async def _rendered_fallback_bar(**context) -> str:
    """The built-in navigation bar from the base template, rendered on its own.

    Only the ``header`` block is rendered: the bar is what these audits are about, and the
    rest of the page needs a context an audit of the header has no business assembling.
    """
    from fullfinity.modules.core.routes.web import (
        get_base_template,
        invalidate_web_template_cache,
        jinja_env,
    )

    invalidate_web_template_cache()
    template = jinja_env.from_string(await get_base_template())
    # `header_html` empty is what selects the built-in bar over a chosen header style.
    ctx = template.new_context({**context, "header_html": ""})
    return "".join(template.blocks["header"](ctx))


async def _composed_web_controller():
    """The composed `web` controller for this database.

    Composed rather than instantiated directly: `navbar_actions` chains through an MRO that only
    exists after composition, which is also the MRO a real request runs on. Calling the raw class
    would test a controller no request ever uses.
    """
    from fullfinity.engine import controller as controller_mod
    from fullfinity.engine.context import env_ctx
    from fullfinity.engine.controller import compose_controllers_for_db

    records = await get_model("Module").filter(state="Installed").all()
    installed = {m.identifier for m in records}
    env = env_ctx.get()
    probe = f"{env.db_name}__navbar_actions_probe"
    try:
        composed = compose_controllers_for_db(probe, installed).get("web")
    finally:
        controller_mod._db_controller_registries.pop(probe, None)
        controller_mod._db_route_registries.pop(probe, None)
    return composed() if composed else None


def _render_bootstrap_actions(actions, context) -> str:
    """The descriptors as the shared chrome macro draws them for the five base headers.

    Rendered through the macro itself rather than a copy of it, so a change to how a base header
    draws a contributed control cannot pass these audits while breaking the real page.
    """
    from fullfinity.modules.website._template_macros import compile_template

    # `compile_template` PREPENDS the shared macros to the source — there is no loader, so an
    # `{% from '_chrome_macros.jinja' import … %}` would raise TemplateNotFound. The macro is
    # already in scope; call it.
    template = compile_template("{{ chrome_action_anchor() }}")
    return template.render(navbar_actions=actions, **context)


class CartDepth(HTMLParser):
    """Records whether the cart widget was emitted inside a collapsing container."""

    def __init__(self):
        super().__init__()
        self.depth = 0          # open ancestors that are a .navbar-collapse
        self._stack = []        # one flag per open tag, so close events unwind right
        self.collapsed = False
        self.seen = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        is_collapse = "navbar-collapse" in (a.get("class") or "")
        # Void elements never close, so they must not push onto the stack.
        if tag not in ("img", "br", "hr", "input", "meta", "link"):
            self._stack.append(is_collapse)
        if is_collapse:
            self.depth += 1
        if a.get("data-component") == "CartWidget":
            self.seen = True
            if self.depth:
                self.collapsed = True

    def handle_endtag(self, tag):
        if self._stack and self._stack.pop():
            self.depth -= 1


class TestCartReachesEveryHeader(TestCase):
    async def _actions(self, **context) -> list:
        """What the shop contributes, as the descriptors a header receives.

        The contribution is DATA now: a module says what its control IS (label, icon, url, the
        island that takes over) and each header renders it in its own markup. So this asks the
        composed controller, which is the same call every header path makes.
        """
        controller = await _composed_web_controller()
        self.assertIsNotNone(controller, "no composed 'web' controller for this database")
        return await controller.navbar_actions(dict(context))

    async def _rendered_actions(self, **context) -> str:
        """Those descriptors as the shared Bootstrap macro draws them.

        The header audits below assert against markup, and the macro is what produces it for the
        five base headers — so the fixture renders through the same path rather than restating it.
        """
        actions = await self._actions(**context)
        return _render_bootstrap_actions(actions, context)

    async def test_the_cart_is_contributed_at_all(self):
        keys = [action.get("key") for action in await self._actions(is_authenticated=False)]
        self.assertIn(
            "shop_cart", keys,
            "the shop contributes no cart control — no header can draw what nothing contributes",
        )
        cart = next(a for a in await self._actions(is_authenticated=False) if a["key"] == "shop_cart")
        self.assertEqual(cart["url"], "/shop/cart", "the cart control no longer links to the cart")
        self.assertEqual(cart["component"], "CartWidget")

    async def test_every_contributed_control_is_a_link_first(self):
        """An island is layered over a link, never used instead of one.

        The anchor is what ships in the HTML, so the control works before hydration, works with
        no JavaScript at all, and can be middle-clicked or opened in a new tab. A descriptor with
        a component and no url would render as a dead div in every header at once.
        """
        for action in await self._actions(is_authenticated=True):
            self.assertTrue(
                (action.get("url") or "").startswith("/"),
                f"contributed control {action.get('key')!r} has no url to fall back to",
            )
            self.assertTrue(action.get("label"), f"{action.get('key')!r} has no accessible name")

    async def test_contributed_icons_can_be_drawn_server_side(self):
        """A named icon must have geometry, or the control renders as an empty box.

        Server-rendered pages have no React to resolve a name with, so `lucide()` draws from the
        published geometry — which covers the names the build scan FOUND. A descriptor naming an
        icon nothing else references is exactly the case that scan can miss.
        """
        from fullfinity.engine.lucide_icons import render_icon

        for action in await self._actions(is_authenticated=True):
            self.assertTrue(
                str(render_icon(action["icon"])).startswith("<svg"),
                f"{action['key']!r} names icon {action['icon']!r}, which has no server-side "
                "geometry — it will render as nothing. Re-run the icon registry generator.",
            )

    async def test_the_wishlist_is_offered_to_a_signed_in_visitor_only(self):
        anonymous = [a["key"] for a in await self._actions(is_authenticated=False)]
        signed_in = [a["key"] for a in await self._actions(is_authenticated=True)]
        self.assertNotIn("shop_wishlist", anonymous)
        self.assertIn("shop_wishlist", signed_in)

    async def test_every_header_style_renders_the_cart(self):
        from fullfinity.modules.website._template_macros import compile_template

        Template = get_model("WebsiteSectionTemplate")
        headers = await Template.filter(category="Header").order_by("identifier ASC").all()
        self.assertTrue(headers, "no header styles installed — the audit would be vacuous")

        actions = await self._actions(is_authenticated=False)
        context = {
            "nav_items": [],
            "is_authenticated": False,
            "user_display_name": "",
            "user_menu_items": [],
            "website_name": "Shop",
            "website_logo": "",
            "company_logo": "",
            "navbar_actions": actions,
        }

        missing = []
        for header in headers:
            compiled = compile_template(header.template or "")
            html = compiled.render(
                settings=dict(header.default_settings or {}),
                section_id="global-header",
                **context,
            )
            if "CartWidget" not in html:
                missing.append(header.identifier)

        self.assertFalse(
            missing,
            f"{len(missing)} header style(s) draw no cart: {missing}. A header renders the "
            "module-contributed actions with chrome_action_anchor() — one that leaves it out "
            "gives its sites a storefront with no way to open the cart.",
        )

    async def test_the_fallback_bar_renders_the_cart(self):
        """The bar a site gets before it picks a header style is a shop's header too."""
        html = await _rendered_fallback_bar(
            **{"nav_items": [], "is_authenticated": False, "t": lambda s, *a, **k: s},
            navbar_actions=await self._actions(is_authenticated=False),
        )

        self.assertIn(
            "CartWidget", html,
            "the built-in navigation bar draws no cart. It is the floor every public "
            "surface falls back to — a site that has chosen no header style has no other.",
        )

    async def test_every_header_style_keeps_the_cart_out_of_the_burger(self):
        """Present is not the same as reachable.

        The assertion above is per-surface in exactly the way this file's own docstring
        complains about: it asks whether the cart is in the markup, and three header styles
        answered yes while rendering it inside their collapsing menu. On a phone that put a
        shopper's basket behind a hamburger tap, stacked underneath the navigation and the
        language picker — and the currency selector and wishlist with it.

        A collapse is for navigation and settings. A control a visitor is mid-task with
        stays in the bar at every width.
        """
        from fullfinity.modules.website._template_macros import compile_template

        Template = get_model("WebsiteSectionTemplate")
        headers = await Template.filter(category="Header").order_by("identifier ASC").all()
        self.assertTrue(headers, "no header styles installed — the audit would be vacuous")

        actions = await self._actions(is_authenticated=False)
        context = {
            "nav_items": [],
            "is_authenticated": False,
            "user_display_name": "",
            "user_menu_items": [],
            "website_name": "Shop",
            "website_logo": "",
            "company_logo": "",
            "navbar_actions": actions,
        }

        buried = []
        for header in headers:
            compiled = compile_template(header.template or "")
            parser = CartDepth()
            parser.feed(
                compiled.render(
                    settings=dict(header.default_settings or {}),
                    section_id="global-header",
                    **context,
                )
            )
            # A header that draws no cart at all is the other test's failure, not this one's.
            if parser.seen and parser.collapsed:
                buried.append(header.identifier)

        self.assertFalse(
            buried,
            f"{len(buried)} header style(s) render the cart inside their collapsing menu: "
            f"{buried}. Pinned controls go through chrome_bar_actions() OUTSIDE the "
            ".navbar-collapse; chrome_menu_actions() is what belongs inside it.",
        )

    async def test_the_fallback_bar_keeps_the_cart_out_of_the_burger(self):
        """The audit above stopped at the header styles, and the bar underneath them kept
        the bug: every module-contributed action sat inside `#navbarNav`, so a phone showed
        a logo, a hamburger, and no way to open the cart, the wishlist or the currency
        picker without opening the menu first.

        This bar renders on every site that has chosen no header style, and on the portal,
        the help centre and the login page besides — so it is not a smaller case than the
        four, it is the widest one.
        """
        parser = CartDepth()
        parser.feed(
            await _rendered_fallback_bar(
                **{"nav_items": [], "is_authenticated": False, "t": lambda s, *a, **k: s},
                navbar_actions=await self._actions(is_authenticated=False),
            )
        )

        self.assertTrue(parser.seen, "no cart in the built-in bar to judge the placement of")
        self.assertFalse(
            parser.collapsed,
            "the built-in navigation bar renders the cart inside its .navbar-collapse. It "
            "is the fallback the chosen header styles fall back TO — a fallback that buries "
            "what they pin is not one.",
        )


class TestPricelistPickerReachesEveryHeader(TestCase):
    """The currency picker is contributed to the same block, so it inherits the same trap.

    A picker that renders in the fallback bar and nowhere else would leave every real
    storefront — all of which run a chosen header style — with prices in one currency and
    no way to change them, which is indistinguishable from not having built it.
    """

    async def _actions(self, pricing=None, **context) -> list:
        """The shop's descriptors, with the pricing props stubbed.

        `_pricing_props` asks the database what the merchant offers; what these audits are about
        is what the header does with the answer, so the answer is supplied.
        """
        controller = await _composed_web_controller()
        self.assertIsNotNone(controller, "no composed 'web' controller for this database")

        async def _stub(_request_context):
            return pricing

        controller._pricing_props = _stub
        return await controller.navbar_actions(dict(context))

    async def _rendered_actions(self, pricing=None, **context) -> str:
        return _render_bootstrap_actions(await self._actions(pricing=pricing, **context), context)

    def _props(self):
        return {
            "options": [
                {"id": 1, "name": "Retail USD", "currency": "USD", "symbol": "$"},
                {"id": 2, "name": "Retail EUR", "currency": "EUR", "symbol": "€"},
            ],
            "currentId": 2,
            "next": "/shop",
        }

    async def test_no_picker_when_the_merchant_offers_no_choice(self):
        """A shop selling in one currency carries no dead control."""
        html = await self._rendered_actions(is_authenticated=False, pricing=None)

        self.assertNotIn("PricelistSelector", html)

    async def test_picker_is_contributed_when_there_is_a_choice(self):
        html = await self._rendered_actions(is_authenticated=False, pricing=self._props())

        self.assertIn("PricelistSelector", html)
        # The SSR placeholder names the currency in force, so the header reads correctly
        # before the island hydrates rather than flashing a blank control.
        self.assertIn("EUR", html)

    async def test_every_header_style_renders_the_picker(self):
        from fullfinity.modules.website._template_macros import compile_template

        Template = get_model("WebsiteSectionTemplate")
        headers = await Template.filter(category="Header").order_by("identifier ASC").all()
        self.assertTrue(headers, "no header styles installed — the audit would be vacuous")

        actions = await self._actions(is_authenticated=False, pricing=self._props())
        context = {
            "nav_items": [],
            "is_authenticated": False,
            "user_display_name": "",
            "user_menu_items": [],
            "website_name": "Shop",
            "website_logo": "",
            "company_logo": "",
            "navbar_actions": actions,
        }

        missing = []
        for header in headers:
            compiled = compile_template(header.template or "")
            html = compiled.render(
                settings=dict(header.default_settings or {}),
                section_id="global-header",
                **context,
            )
            if "PricelistSelector" not in html:
                missing.append(header.identifier)

        self.assertFalse(
            missing,
            f"{len(missing)} header style(s) draw no currency picker: {missing}.",
        )

    async def test_the_picker_is_resolved_by_the_call_the_header_makes(self):
        """The ordering hazard is gone by construction — this pins that it stays gone.

        The props used to be assigned into the render context on a hook, and the header was
        rendered *inside* `_build_render_context`: an extension that assigned after its own
        `super()` returned had already missed it, so the picker rendered in its "nothing to choose
        between" branch, was memoised, and was absent from all four header styles while present on
        the fallback bar. Three surfaces, one cause, and no test could see it because each handed
        the rendered actions in by hand.

        Now the header ASKS: it awaits `navbar_actions`, which resolves the props on the way. There
        is no earlier hook to miss and no later one to be too late. So what this asserts is that
        the shop's control comes from that call and not from a context variable something else has
        to remember to set first.
        """
        from fullfinity.engine import controller as controller_mod
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.controller import compose_controllers_for_db

        # The composed class, not the raw one: `navbar_actions` chains through an MRO that only
        # exists after composition, which is also the MRO a real request runs on.
        records = await get_model("Module").filter(state="Installed").all()
        installed = {m.identifier for m in records}
        env = env_ctx.get()
        probe = f"{env.db_name}__navbar_actions_probe"
        try:
            composed = compose_controllers_for_db(probe, installed).get("web")
        finally:
            controller_mod._db_controller_registries.pop(probe, None)
            controller_mod._db_route_registries.pop(probe, None)
        self.assertIsNotNone(composed, "no composed 'web' controller for this database")

        controller = composed()

        async def _stub(_request_context):
            return self._props()

        controller._pricing_props = _stub

        # An EMPTY context: nothing has run before this, which is the situation the old hook
        # ordering got wrong.
        keys = [a.get("key") for a in await controller.navbar_actions({})]
        self.assertIn(
            "shop_pricelist", keys,
            "the currency picker is not contributed by `navbar_actions`, so it depends on "
            "something else populating the context first — which is the ordering bug this "
            "replaced.",
        )

    async def test_two_asks_on_one_render_give_one_cart(self):
        """A page render asks for the actions TWICE — the answer must not grow.

        The chrome header is rendered before the page and needs the list; the page render needs
        the same list. Both ask. The memo used to live inside `navbar_actions` itself, so the
        second ask reached ecommerce, ecommerce called `super()`, and `super()` handed back the
        very list ecommerce had already appended its cart and wishlist to — which it then
        appended to again. Every page of a site with a storefront drew two carts and two hearts,
        and nothing failed: each existing test asked exactly once.

        So the memo now sits outside the chain (`resolve_navbar_actions`), and this asks twice.
        """
        from fullfinity.engine import controller as controller_mod
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.controller import compose_controllers_for_db

        records = await get_model("Module").filter(state="Installed").all()
        installed = {m.identifier for m in records}
        env = env_ctx.get()
        probe = f"{env.db_name}__navbar_actions_twice_probe"
        try:
            composed = compose_controllers_for_db(probe, installed).get("web")
        finally:
            controller_mod._db_controller_registries.pop(probe, None)
            controller_mod._db_route_registries.pop(probe, None)
        self.assertIsNotNone(composed, "no composed 'web' controller for this database")

        controller = composed()

        async def _stub(_request_context):
            return self._props()

        controller._pricing_props = _stub

        # One render's context, authenticated so the wishlist is contributed too. Asked twice
        # through the CHAIN, which is what the header and the page each used to do directly.
        render_context = {"is_authenticated": True}
        first = await controller.navbar_actions(render_context)
        second = await controller.navbar_actions(render_context)

        for label, actions in (("first", first), ("second", second)):
            keys = [a.get("key") for a in actions]
            for key in ("shop_cart", "shop_wishlist"):
                self.assertEqual(
                    keys.count(key), 1,
                    f"{key} appears {keys.count(key)} times on the {label} ask — the header "
                    f"draws one control per descriptor, so a repeated descriptor is a repeated "
                    f"icon in the bar. Keys: {keys}",
                )
        # And the resolver hands both askers the SAME list, so the work is done once.
        resolved = await controller.resolve_navbar_actions(render_context)
        self.assertIs(
            resolved, await controller.resolve_navbar_actions(render_context),
            "the two asks composed the list twice; the header and the page must be handed the "
            "same resolved list.",
        )
        self.assertEqual(
            [a.get("key") for a in resolved].count("shop_cart"), 1,
            "the resolved list the templates render carries a duplicate cart.",
        )
