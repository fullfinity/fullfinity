# SPDX-License-Identifier: Apache-2.0
"""Free-edition attribution: who carries it, and which way it fails.

The gate has two inputs — does this SURFACE opt in, and is this install LICENSED — and the
dangerous combination is the one you get by omission. It shipped wrong twice, both times in
the direction that stamps someone who should not be stamped:

  * the template asked `show_attribution and not is_enterprise` while the licence verdict was
    resolved server-side into `show_attribution` instead of passed as `is_enterprise`. An
    undefined name is falsy in Jinja, so `not is_enterprise` read TRUE and a LICENSED install
    got stamped on its customer-facing portal.
  * the surface half was a CLASS ATTRIBUTE (`shows_attribution`) read off `self` — but every
    public controller composes into one class per database, so with the portal installed it
    resolved True for website pages too, and a free-edition customer's own site carried our
    branding. There is no `self` that can tell those two surfaces apart, so the opt-in is now
    a call the surface makes: `attribution_context()`.

So these tests pin the direction of failure, not just the happy path: an omission must lose
the attribution on a free install (harmless), never add it on a paying one (embarrassing,
and in front of that customer's own clients) — nor on a customer's own website, ever.

Run: ./fullfinity-server -c config.yaml test --module core -k public_chrome
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.controller import get_controller
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.routes.web import WebController


class TestPublicChromeAttribution(TestCase):
    async def test_licensed_install_is_never_stamped(self):
        """The whole point of the gate. Tests run under the dev licence bypass, so the
        install reads as licensed and an opted-in surface must still render nothing."""
        attribution = await WebController().attribution_context()
        self.assertFalse(
            attribution["show_attribution"],
            "a LICENSED install rendered free-edition attribution — this is the failure that "
            "puts our branding on a paying customer's portal, in front of their own clients",
        )

    async def test_free_install_is_stamped(self):
        """The gate must actually fire when the install is unlicensed, or it is decoration."""
        import fullfinity.engine.licensing as licensing

        original = licensing._validate_config
        licensing._validate_config = lambda env: _false()
        try:
            attribution = await WebController().attribution_context()
        finally:
            licensing._validate_config = original
        self.assertTrue(
            attribution["show_attribution"],
            "an unlicensed install rendered no attribution — the gate never fires",
        )

    async def test_the_shared_chrome_never_stamps_anything(self):
        """The chrome every public page is drawn with cannot decide this, and must not try.

        It is shared by the portal and by the customer's own website, and it is handed no way
        to tell which it is drawing — so its answer is always no, and a surface that IS our
        product UI puts the opt-in on its own context. A class attribute read off `self` is
        exactly what put our branding on a customer's website when the portal was installed.
        """
        chrome = await WebController().public_chrome_context()

        self.assertFalse(chrome["show_attribution"])
        self.assertFalse(
            any(hasattr(k, "shows_attribution") for k in WebController.__mro__),
            "the surface-blind class attribute is back; one composed class serves every "
            "public surface, so it answers for all of them at once",
        )

    async def test_a_licence_error_fails_closed(self):
        """If the licence check raises, lose the attribution rather than guess.

        The safe direction is unambiguous here: a free install that goes unstamped costs
        nothing, a paying one that gets stamped is a support ticket.
        """
        import fullfinity.engine.licensing as licensing

        original = licensing._validate_config

        async def _boom(env):
            raise RuntimeError("licence backend unavailable")

        licensing._validate_config = _boom
        try:
            attribution = await WebController().attribution_context()
        finally:
            licensing._validate_config = original
        self.assertFalse(
            attribution["show_attribution"],
            "a failing licence check fell OPEN and stamped the page",
        )

    async def test_chrome_carries_the_company_identity(self):
        """Name AND logo come back together — resolving only one is what left the footer
        rendering a bare '© <year>' with nothing owning the copyright."""
        with self.env.elevated() if hasattr(self.env, "elevated") else _nullctx():
            company = await get_model("Company").filter().order_by("id ASC").first()
        chrome = await WebController().public_chrome_context()
        self.assertIn("site_name", chrome)
        self.assertIn("company_logo", chrome)
        if company and company.name:
            self.assertEqual(chrome["site_name"], company.name)

    def test_the_chrome_resolver_survives_composition(self):
        """Controllers are composed PER DATABASE, so a surface that declares
        `__inherit__ = "web"` has `Controller` as its Python base and only reaches the chrome
        resolver through the composed MRO. Assert the composed class really exposes it.

        (Whether the PORTAL specifically opts in is asserted in the portal suite, where the
        portal module is installed — a core-only run has no portal to compose.)
        """
        from fullfinity.engine.controller import compose_controllers_for_db
        from fullfinity.engine.module_registry import get_installed_modules

        installed = set(get_installed_modules(self.env.db_name) or [])
        composed = compose_controllers_for_db(self.env.db_name, installed).get("web") or get_controller("web")
        self.assertIsNotNone(composed, "no composed 'web' controller for this database")
        self.assertTrue(
            hasattr(composed, "public_chrome_context"),
            "the composed web controller has no public_chrome_context — every surface that "
            "calls it through the composed MRO would fail at render time",
        )


async def _false():
    return False


class _nullctx:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


class TestSurfaceStamp(TestCase):
    """Every public surface stamps what it is on <body>.

    `ff-surface-<name>` is what lets a boxed theme exclude a surface that must stay
    full-bleed (`body.ff-surface-portal { --theme-content_width: none }`). It is taken from
    the controller's own `_name`, so a surface added later labels itself rather than needing
    to be listed anywhere.
    """

    def test_the_shell_stamps_the_surface_and_theme(self):
        import inspect
        from fullfinity.modules.core.routes import web

        source = inspect.getsource(web)
        self.assertIn(
            '"_surface"', source,
            "the base context no longer supplies _surface — <body> falls back to 'web' for "
            "every surface, and a boxed theme loses the only hook it has to opt one out",
        )

    def test_the_portal_names_itself_rather_than_inheriting_web(self):
        from fullfinity.modules.portal.routes.portal import PortalController

        self.assertEqual(
            PortalController._name, "portal",
            "the portal's surface class is derived from _name; if it changes, a theme's "
            "`body.ff-surface-portal` opt-out stops matching silently",
        )
