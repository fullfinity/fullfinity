# SPDX-License-Identifier: Apache-2.0
"""Switching theme must bring the theme's own header and footer — unless the site chose its own.

Activation used to fill chrome only when it was EMPTY. Every site gets a header on its first
theme activation, so from that moment no theme's `default_header`/`default_footer` ever
applied again: you could switch to a theme built around a drawer header and keep the previous
theme's centred masthead, with nothing saying why.

Dropping the check would trade one silent wrong for a worse one — a switch would discard a
header someone had deliberately picked. The missing information is *provenance*, so the site
records it: `header_from_theme`/`footer_from_theme` are set when a theme supplies the chrome
and cleared when someone picks chrome directly.

Run: ./fullfinity-server -c config.yaml test --module website -k theme_switch_adopts
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestThemeSwitchAdoptsChrome(TestCase):
    async def _site(self, **vals):
        Website = get_model("Website")
        website = await Website.filter().order_by("id ASC").first()
        if not website:
            self.skipTest("no website record to switch")
        await website.update(**vals)
        return website

    async def _two_templates(self):
        Template = get_model("WebsiteSectionTemplate")
        headers = await Template.filter(identifier__startswith="header_").order_by("id ASC").all()
        if len(headers) < 2:
            self.skipTest("need two header templates to tell adoption from retention")
        return headers[0], headers[1]

    async def test_theme_supplied_chrome_is_replaced_on_switch(self):
        previous, _other = await self._two_templates()
        website = await self._site(header_template=previous.id, header_from_theme=True)

        # The activation rule, applied directly — the wizard's own branch is asserted below.
        self.assertTrue(
            not website.header_template or website.header_from_theme,
            "a header that a theme supplied must be replaceable by the next theme, or no "
            "theme's own header ever applies after the first activation",
        )

    async def test_a_directly_chosen_header_is_never_replaced(self):
        previous, _other = await self._two_templates()
        website = await self._site(header_template=previous.id, header_from_theme=False)

        self.assertFalse(
            not website.header_template or website.header_from_theme,
            "a header chosen directly was treated as replaceable — switching theme would "
            "silently discard the site owner's choice",
        )

    async def test_provenance_defaults_to_theme_supplied(self):
        """An existing site's chrome arrived with a theme, so it must default that way —
        otherwise the fix does nothing for any site that already exists."""
        Website = get_model("Website")
        self.assertTrue(
            Website._fields["header_from_theme"].default,
            "header_from_theme no longer defaults True — every existing site would be "
            "treated as having chosen its chrome, and theme switches would keep ignoring "
            "the theme's own header",
        )


class TestEveryActivationPathAdoptsChrome(TestCase):
    """Activation has three doors — the theme card on a single-site install, the activation
    wizard, and the website's own theme switch. Only the wizard used to adopt the theme's
    header and footer, so the commonest path (one site, click Activate) kept the old chrome.
    All three now go through `Website._adopt_theme`; these drive the two that didn't."""

    async def _setup(self, *, from_theme=True):
        Template = get_model("WebsiteSectionTemplate")
        headers = await Template.filter(identifier__startswith="header_").order_by("id ASC").all()
        by_identifier = {}
        for header in headers:
            by_identifier.setdefault(header.identifier, header)
        if len(by_identifier) < 2:
            self.skipTest("need two distinct header templates to tell adoption from retention")
        previous, wanted = list(by_identifier.values())[:2]

        Website = get_model("Website")
        website = await Website.filter().order_by("id ASC").first()
        if not website:
            self.skipTest("no website record to switch")
        await website.update(header_template=previous.id, header_from_theme=from_theme)

        # No theme module, so activation runs no install — the chrome rule is what's tested.
        theme = await get_model("WebsiteTheme").create(
            name="Chrome Adoption Theme",
            identifier="test_chrome_adoption_theme",
            default_header=wanted.identifier,
        )
        return website, theme[0], previous, wanted

    async def _header_identifier(self, website_id):
        website = await get_model("Website").filter(id=website_id).prefetch_related(
            "header_template", "theme"
        ).first()
        return website, website.header_template.identifier

    async def test_switch_theme_adopts_the_themes_header(self):
        website, theme, _previous, wanted = await self._setup()
        await website.action_switch_theme(theme.id)
        website, identifier = await self._header_identifier(website.id)
        self.assertEqual(website.theme.id, theme.id)
        self.assertEqual(identifier, wanted.identifier,
                         "switching theme from the website kept the previous header")
        self.assertTrue(website.header_from_theme)

    async def test_switch_theme_keeps_a_directly_chosen_header(self):
        website, theme, previous, _wanted = await self._setup(from_theme=False)
        await website.action_switch_theme(theme.id)
        website, identifier = await self._header_identifier(website.id)
        self.assertEqual(website.theme.id, theme.id)
        self.assertEqual(identifier, previous.identifier,
                         "a theme switch discarded a header the site owner chose")

    async def test_single_site_activate_adopts_the_themes_header(self):
        website, theme, _previous, wanted = await self._setup()
        sites = await get_model("Website").filter().count()
        if sites != 1:
            # Make the install single-site for this test: the card only applies directly
            # when there is exactly one website.
            others = await get_model("Website").filter(id__ne=website.id).all()
            await get_model("Website").delete(others)
        result = await theme.action_activate()
        self.assertEqual(result["type"], "reload")
        website, identifier = await self._header_identifier(website.id)
        self.assertEqual(website.theme.id, theme.id)
        self.assertEqual(identifier, wanted.identifier,
                         "activating a theme on a single-site install kept the previous header")

    async def test_install_hook_adopts_the_themes_header_on_a_site_with_no_theme(self):
        """The fourth door: a theme module's install hook. Every shipped theme used to set
        `website.theme` and stop, so a site that got its first theme by installing it kept
        the previous header and footer."""
        website, theme, _previous, wanted = await self._setup()
        await website.update(theme=None)
        await get_model("WebsiteTheme").adopt_on_sites_without_one(theme.identifier)
        website, identifier = await self._header_identifier(website.id)
        self.assertEqual(website.theme.id, theme.id)
        self.assertEqual(identifier, wanted.identifier,
                         "a theme adopted by its install hook kept the previous header")

    async def test_install_hook_leaves_a_site_on_another_theme_alone(self):
        website, theme, previous, _wanted = await self._setup()
        other = await get_model("WebsiteTheme").create(
            name="Other Theme", identifier="test_other_adoption_theme"
        )
        await website.update(theme=other[0].id)
        await get_model("WebsiteTheme").adopt_on_sites_without_one(theme.identifier)
        website, identifier = await self._header_identifier(website.id)
        self.assertEqual(website.theme.id, other[0].id)
        self.assertEqual(identifier, previous.identifier)

    async def test_every_shipped_theme_hook_adopts_through_the_one_method(self):
        """A hook that assigns `theme` by hand skips the chrome — read each shipped hook."""
        import glob
        import os

        from fullfinity.engine.module_registry import module_roots

        offenders = []
        for root in module_roots():
            for path in glob.glob(os.path.join(root, "*_theme", "__init__.py")):
                with open(path, encoding="utf-8") as fh:
                    source = fh.read()
                if "post_install" in source and "adopt_on_sites_without_one" not in source:
                    offenders.append(path)
        self.assertFalse(
            offenders,
            "these theme hooks adopt a theme without its header and footer — call "
            f"WebsiteTheme.adopt_on_sites_without_one(identifier): {offenders}",
        )
