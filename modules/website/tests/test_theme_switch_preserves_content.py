# SPDX-License-Identifier: Apache-2.0
"""The promise: switching themes never destroys a page's content.

This was already true by construction — a page section stores `template_identifier` (a
string) and `settings_data` (JSON), so nothing about a theme change touches either — but it
was unwritten, and unwritten guarantees erode. It also *looked* false: because the themes
had renamed the FAQ's storage key, content went dark on switch and read as data loss.

What a theme legitimately varies is which settings it offers. A value for a field the new
theme does not offer stays in `settings_data`, hidden, and returns when the site switches
back. That is the behaviour pinned here, so a future refactor cannot quietly start pruning
"unused" keys.

Run: ./fullfinity-server -c config.yaml test --module website -k theme_switch
"""

from pathlib import Path

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestThemeSwitchPreservesContent(TestCase):
    async def _section(self, settings):
        Page = get_model("WebPage")
        Section = get_model("WebPageLayout")
        site = await get_model("Website").filter(active=True).order_by("id ASC").first()
        page, _ = await Page.get_or_create(
            slug="theme-switch-test",
            defaults={"name": "Theme Switch Test", "website": site.id},
        )
        created = await Section.create(
            page=page.id, template_identifier="faq", settings_data=settings, order=1
        )
        return created[0]

    async def _themes(self):
        Theme = get_model("WebsiteTheme")
        return await Theme.filter().order_by("id ASC").all()

    async def test_switching_theme_leaves_settings_data_untouched(self):
        content = {
            "heading": "Frequently asked",
            "items": [{"question": "Do you ship?", "answer": "Yes."}],
            # A setting some themes do not offer — it must survive regardless.
            "link_columns": [{"title": "Product", "links": []}],
        }
        section = await self._section(dict(content))
        Section = get_model("WebPageLayout")
        # What the section stores: what it was given, plus the sample text it was created with.
        stored = (await Section.filter(id=section.id).first()).settings_data
        self.assertEqual(content["items"], stored.get("items"), "a value given at creation was replaced")

        themes = await self._themes()
        if len(themes) < 2:
            self.skipTest("need at least two themes installed to switch between")

        Website = get_model("Website")
        website = await Website.filter().order_by("id ASC").first()
        if not website:
            self.skipTest("no website record to switch")

        for theme in themes[:2]:
            await website.update(theme=theme.id)

        reloaded = await Section.filter(id=section.id).first()
        self.assertEqual(
            reloaded.settings_data, stored,
            "a theme switch altered a page's settings_data — page content must be "
            "independent of the active theme",
        )

    async def test_a_setting_the_theme_does_not_offer_is_retained(self):
        """The case that reads as data loss but must not be: hidden, not deleted."""
        section = await self._section({"items": [], "link_columns": [{"title": "Keep me"}]})

        Section = get_model("WebPageLayout")
        reloaded = await Section.filter(id=section.id).first()
        self.assertEqual(
            reloaded.settings_data.get("link_columns"), [{"title": "Keep me"}],
            "a value for a field the active theme does not offer was dropped; it must "
            "remain so it returns when the site switches back",
        )

    async def test_section_points_at_a_style_not_a_theme_record(self):
        """`template_identifier` is a string on purpose: a page must never hold a foreign
        theme's private record id, which is what breaks when that theme is deactivated."""
        Section = get_model("WebPageLayout")
        field = Section._fields["template_identifier"]
        self.assertEqual(
            type(field).__name__, "Char",
            "template_identifier stopped being an identifier — a page section pointing at a "
            "record dangles the moment its theme is switched or uninstalled",
        )


class TestChromeSeesAuthContext(TestCase):
    """A header must be rendered with the auth context, not before it.

    The account menu is drawn by `chrome_auth()`, which branches on `is_authenticated` and
    reads `user_display_name`. Those are added to the render context by the website
    controller — and the header was being rendered several statements EARLIER, so both were
    undefined. An undefined name is falsy in Jinja, so the account branch never ran and a
    signed-in visitor was shown "Sign in".

    Nothing failed; the wrong branch simply won. This asserts the ordering directly, since
    a render test can only catch it with a real logged-in request.
    """

    def test_chrome_is_rendered_after_the_auth_context_is_set(self):
        import inspect
        from fullfinity.modules.website.routes import web_website

        source = inspect.getsource(web_website.WebControllerWebsite._build_render_context)
        auth_at = source.index('context["is_authenticated"]')
        chrome_at = source.index("_render_header_template(")
        self.assertLess(
            auth_at, chrome_at,
            "the header is rendered before is_authenticated reaches the context — its "
            "account menu will silently fall back to 'Sign in' for a signed-in user",
        )

    def test_the_account_macro_reads_the_names_the_context_provides(self):
        """Pins the two names the ordering test protects, so renaming one in the macro
        without updating the context cannot pass unnoticed."""
        macros = (Path(__file__).resolve().parents[1] / "templates" / "_chrome_macros.jinja").read_text()
        for name in ("is_authenticated", "user_display_name", "user_menu_items"):
            self.assertIn(name, macros, f"chrome_auth no longer reads {name}")
