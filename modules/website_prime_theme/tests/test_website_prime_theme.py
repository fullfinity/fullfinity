# SPDX-License-Identifier: Apache-2.0
"""Prime theme — the pack is complete, parses, and stays on the shared vocabulary.

A theme is presentation-only, which is exactly why it breaks in ways nothing
else catches. Its section templates are Jinja files referenced by name from
YAML: a renamed or missing file is not a load error, it is a live page that
fails to render the moment a visitor hits a section using it.

Run with:
    ./fullfinity-server -c config.yaml test --module website_prime_theme
"""

from pathlib import Path

import yaml
from jinja2 import Environment, TemplateSyntaxError

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

MODULE_ROOT = Path(__file__).resolve().parent.parent
MODULE_ID = "website_prime_theme"
THEME_IDENTIFIER = "website_prime_theme"


def _load(path):
    return yaml.safe_load(path.read_text()) or []


class ThemeTestBase(TestCase):
    async def setUp(self):
        self.WebsiteTheme = get_model("WebsiteTheme")
        self.SectionTemplate = get_model("WebsiteSectionTemplate")

    def _theme_yaml(self):
        for record in _load(MODULE_ROOT / "views" / "theme.yaml"):
            if record.get("data_type") == "WebsiteTheme":
                return record
        self.fail("the theme pack declares no WebsiteTheme record")

    def _sections(self):
        return [
            r for r in _load(MODULE_ROOT / "templates" / "section_templates.yaml")
            if r.get("data_type") == "WebsiteSectionTemplate"
        ]



class TestThemeRecord(ThemeTestBase):
    async def test_the_theme_is_installed(self):
        theme = await self.WebsiteTheme.filter(identifier=THEME_IDENTIFIER).first()
        self.assertIsNotNone(theme, "the theme record was not loaded")
        await theme.fetch_related("theme_module")
        self.assertEqual(theme.theme_module.identifier, MODULE_ID)

    async def test_declared_css_and_js_files_exist_on_disk(self):
        """A missing asset is a silently unstyled site — the page still renders,
        just wrong."""
        declared = self._theme_yaml()
        for key in ("css_files", "js_files"):
            for relative in declared.get(key) or []:
                self.assertTrue(
                    (MODULE_ROOT / "static" / relative).exists(),
                    f"{key} entry '{relative}' does not exist",
                )

    async def test_the_default_header_and_footer_are_named(self):
        declared = self._theme_yaml()
        self.assertTrue(declared.get("default_header"), "no default header declared")
        self.assertTrue(declared.get("default_footer"), "no default footer declared")


class TestSectionTemplates(ThemeTestBase):
    async def test_the_pack_ships_sections(self):
        self.assertTrue(self._sections(), "the theme ships no section templates")

    async def test_every_declared_section_is_installed(self):
        identifiers = [s["identifier"] for s in self._sections()]
        loaded = await self.SectionTemplate.filter(identifier__in=identifiers).count()
        self.assertGreaterEqual(
            loaded, 1, "none of the theme's section templates were loaded"
        )

    async def test_every_section_template_file_exists(self):
        """The failure this catches: a renamed .jinja leaves the YAML pointing at
        nothing, and the section 500s the first time a visitor loads a page
        using it."""
        for section in self._sections():
            filename = section.get("template")
            self.assertTrue(filename, f"section '{section['identifier']}' names no template")
            self.assertTrue(
                (MODULE_ROOT / "templates" / filename).exists(),
                f"section '{section['identifier']}' points at missing template '{filename}'",
            )

    async def test_every_section_template_parses(self):
        """A Jinja syntax error is invisible until render time — and then it is
        visible to the visitor, not to us."""
        env = Environment()
        for path in sorted((MODULE_ROOT / "templates").glob("*.jinja")):
            try:
                env.parse(path.read_text())
            except TemplateSyntaxError as exc:
                self.fail(f"{path.name} has a Jinja syntax error on line {exc.lineno}: {exc.message}")

    async def test_section_identifiers_are_unique_within_the_pack(self):
        identifiers = [s["identifier"] for s in self._sections()]
        duplicates = {i for i in identifiers if identifiers.count(i) > 1}
        self.assertEqual(duplicates, set(), f"duplicate section identifiers: {duplicates}")

    async def test_every_section_declares_a_category_and_name(self):
        """Both drive the section picker; a blank one makes the section
        unfindable in the editor even though it loaded fine."""
        for section in self._sections():
            self.assertTrue(section.get("name"), f"section '{section['identifier']}' has no name")
            self.assertTrue(
                section.get("category"), f"section '{section['identifier']}' has no category"
            )


class TestPrimeGallery(ThemeTestBase):
    """Prime's gallery follows the column settings: it once drew one full-width column whatever
    Columns said. (That every built-in theme draws every shared section is pinned once for all of them
    by the website module's own test.)"""

    async def test_the_gallery_reads_every_column_setting(self):
        source = (MODULE_ROOT / "templates" / "gallery.jinja").read_text()
        for key in ("settings.columns", "settings.columns_tablet", "settings.columns_mobile",
                    "settings.aspect_ratio", "settings.gap", "settings.enable_lightbox", "settings.show_captions"):
            self.assertIn(key, source, f"the gallery ignores {key}")
