# SPDX-License-Identifier: Apache-2.0
"""Fixture for `rename_font_settings_to_their_variables`, and the rule behind it.

A theme setting's `id` IS the CSS variable it writes: id `band` emits `--theme-band`. There
is no translation layer, which is exactly why the two font settings were broken — they were
declared as `heading`/`body` while every theme's stylesheet, and the shell's own defaults,
read `--theme-heading_font`/`--theme-body_font`.

Nothing failed. The builder rendered the picker, the value saved, the webfont downloaded,
and the page kept its old typeface. Six controls across three themes were dead this way, and
the only way to notice was to change one and stare at the page. `test_theme_contract`'s
`TestEverySettingIsWiredToSomething` now audits that mechanically.

Run: ./fullfinity-server -c config.yaml test --module website -k font_setting
"""

import glob
import os

import yaml

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.website.migrations import rename_font_settings_to_their_variables

_MODULES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


class TestFontSettingVocabulary(TestCase):
    def test_no_theme_still_declares_the_old_font_ids(self):
        """The bare names are what made the settings inert; they must not come back."""
        for path in sorted(glob.glob(os.path.join(_MODULES, "website_*_theme", "views", "theme.yaml"))):
            with open(path, "r", encoding="utf-8") as fh:
                record = next(
                    r for r in (yaml.safe_load(fh) or []) if r.get("data_type") == "WebsiteTheme"
                )
            ids = {
                setting.get("id")
                for group in record.get("settings_schema") or []
                for setting in group.get("settings") or []
            }
            theme = os.path.basename(os.path.dirname(os.path.dirname(path)))
            for dead in ("heading", "body"):
                self.assertNotIn(
                    dead, ids,
                    f"{theme} declares the font setting as '{dead}', which emits "
                    f"--theme-{dead} — nothing reads that. Use '{dead}_font'.",
                )

    def test_the_shell_loads_webfonts_under_the_new_names(self):
        """The webfont loader keys on the same ids. Renaming the settings without it would
        swap one silent failure (font set, never applied) for another (never downloaded)."""
        shell = os.path.join(_MODULES, "core", "templates", "web_base_template.jinja")
        with open(shell, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn(
            "['heading_font', 'body_font']", content,
            "the shell's webfont loader no longer keys on the font setting ids — a chosen "
            "font would resolve to a face the browser never downloads",
        )


class TestRenameFontSettings(TestCase):
    async def _theme(self, settings):
        Theme = get_model("WebsiteTheme")
        theme = await Theme.filter().order_by("id ASC").first()
        if not theme:
            self.skipTest("no theme record to migrate")
        await theme.update(settings_data=settings)
        return theme

    async def test_moves_a_saved_font_onto_the_variable_name(self):
        theme = await self._theme({"heading": "'Space Grotesk', sans-serif", "primary": "#000"})

        await rename_font_settings_to_their_variables(self.env)

        Theme = get_model("WebsiteTheme")
        reloaded = await Theme.filter(id=theme.id).first()
        self.assertEqual(reloaded.settings_data.get("heading_font"), "'Space Grotesk', sans-serif")
        self.assertNotIn("heading", reloaded.settings_data)
        self.assertEqual(reloaded.settings_data.get("primary"), "#000", "other settings altered")

    async def test_never_overwrites_a_font_already_chosen_under_the_new_name(self):
        theme = await self._theme({"body": "'Old', serif", "body_font": "'New', sans-serif"})

        await rename_font_settings_to_their_variables(self.env)

        Theme = get_model("WebsiteTheme")
        reloaded = await Theme.filter(id=theme.id).first()
        self.assertEqual(reloaded.settings_data.get("body_font"), "'New', sans-serif")
        self.assertNotIn("body", reloaded.settings_data)

    async def test_is_a_no_op_with_nothing_to_move(self):
        """Replayed once per database via the id clock, and a fresh install never held the
        old keys — so it must do nothing rather than fail."""
        await self._theme({"heading_font": "'Inter', sans-serif"})
        await rename_font_settings_to_their_variables(self.env)
        await rename_font_settings_to_their_variables(self.env)

        Theme = get_model("WebsiteTheme")
        reloaded = await Theme.filter().order_by("id ASC").first()
        self.assertEqual(reloaded.settings_data.get("heading_font"), "'Inter', sans-serif")
