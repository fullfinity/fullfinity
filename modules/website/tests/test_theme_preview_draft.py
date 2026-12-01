# SPDX-License-Identifier: Apache-2.0
"""The builder's theme draft is the WHOLE settings map — an empty one is a real draft.

Picking a palette preset in the page builder drafts the theme's settings and reloads the
preview against them; Save writes the same map to `settings_data`. Every shipped theme's
first preset is its own default palette, declared as `settings: {}` — "no overrides, use
what the theme declares". That empty map was indistinguishable from "no draft", so
selecting the default preset previewed the palette the site was already saved with, and
the choice only appeared after Save. Four of the five shipped themes call that preset
"Default"; Prime calls it "Evergreen", which is how it was reported.

Run: ./fullfinity-server -c config.yaml test --module website -k theme_preview_draft
"""

import glob
import os

import yaml

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

_MODULES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

_SCHEMA = [
    {
        "name": "Colors",
        "settings": [
            {"type": "color", "id": "primary", "label": "Accent", "default": "#186145"},
            {"type": "font", "id": "body_font", "label": "Body Font", "default": "'Inter', sans-serif"},
        ],
    }
]


class TestThemeDraftResolution(TestCase):
    async def _theme(self, settings_data, css_variables=None):
        Theme = get_model("WebsiteTheme")
        return await Theme.create(
            name="Draft Fixture",
            identifier="draft_fixture_theme",
            settings_schema=_SCHEMA,
            settings_data=settings_data,
            css_variables=css_variables or {},
        )

    async def test_an_empty_draft_renders_the_themes_declared_defaults(self):
        """The reported bug: the default preset previews as the saved palette."""
        theme = await self._theme({"primary": "#a4462a"})

        resolved = theme[0].resolve_variables(draft={})

        self.assertEqual(
            resolved["primary"], "#186145",
            "an empty draft resolved to the SAVED palette — selecting a theme's default "
            "preset shows no change in the preview until it has been saved",
        )

    async def test_no_draft_still_renders_what_is_saved(self):
        theme = await self._theme({"primary": "#a4462a"})

        self.assertEqual(theme[0].resolve_variables()["primary"], "#a4462a")
        self.assertEqual(theme[0].resolve_variables(draft=None)["primary"], "#a4462a")

    async def test_a_draft_replaces_the_saved_settings_rather_than_overlaying_them(self):
        """The panel holds the whole map and Save writes it whole, so the preview must
        show a setting the draft drops falling back to the theme's default — not the
        value it happens to still be saved with."""
        theme = await self._theme({"primary": "#a4462a", "body_font": "'Georgia', serif"})

        resolved = theme[0].resolve_variables(draft={"primary": "#0f5b78"})

        self.assertEqual(resolved["primary"], "#0f5b78")
        self.assertEqual(
            resolved["body_font"], "'Inter', sans-serif",
            "a draft overlaid the saved settings instead of replacing them, so it cannot "
            "express the removal of a setting — which is what a default preset is",
        )

    async def test_the_theme_stylesheet_still_outranks_a_declared_default(self):
        """Precedence below the draft is unchanged: defaults, then `css_variables`."""
        theme = await self._theme({}, css_variables={"primary": "#635bff"})

        self.assertEqual(theme[0].resolve_variables(draft={})["primary"], "#635bff")


class TestEveryThemeShipsAnEmptyDefaultPreset(TestCase):
    """The shape that made this a whole-product bug rather than one theme's: every shipped
    theme offers its own palette as a preset with no settings at all."""

    def test_the_first_preset_of_every_theme_declares_no_settings(self):
        found = 0
        for path in sorted(glob.glob(os.path.join(_MODULES, "website_*_theme", "views", "theme.yaml"))):
            with open(path, "r", encoding="utf-8") as fh:
                record = next(
                    r for r in (yaml.safe_load(fh) or []) if r.get("data_type") == "WebsiteTheme"
                )
            presets = record.get("presets") or []
            if not presets:
                continue
            found += 1
            theme = os.path.basename(os.path.dirname(os.path.dirname(path)))
            self.assertFalse(
                presets[0].get("settings"),
                f"{theme}'s first preset now carries settings — if a theme's default "
                "palette stops being the empty one, the empty draft this pins is no "
                "longer what the builder sends for it",
            )
        self.assertTrue(found, "no shipped theme declares presets — the audit passed vacuously")
