# SPDX-License-Identifier: Apache-2.0
"""A page-builder section's copy is translated PER SECTION, not per phrase.

Section content lives in `WebsitePageSection.settings_data`, a JSON blob whose keys come
from the section template's own schema — so there is no `Char` field to annotate, and the
translatable leaves are addressed by path instead (`settings_data.heading`). The blob's
shape is unchanged; the key is a path rather than a field name.

What this replaces: section templates render `{{ t(settings.heading) }}`, which sent the
merchant's own copy through the shared catalog keyed by English TEXT. Two sections that both
said "Get Started" shared one translation, and that entry collided with the UI vocabulary of
the same words. Keyed by the record, neither is possible.

The split that makes it work without touching a single theme template: the merchant's
`settings_data` is overlaid before the merge, while the template's `default_settings` keeps
going through `t()` — correct, because those strings are shipped by the module and every
section using that template shares them.

Run with:
    ./fullfinity-server -c config.yaml test --module website -k SectionContentTranslation
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import language_ctx
from fullfinity.engine.field_translation import TRANSLATIONS_FIELD
from fullfinity.engine.testing import TestCase


class TestSectionContentTranslation(TestCase):
    ENGLISH = "Loved by Teams Worldwide"
    GERMAN = "Weltweit von Teams geschätzt"

    async def setUp(self):
        self.Section = get_model("WebsitePageSection")
        self.Template = get_model("WebsiteSectionTemplate")
        self.schema = [
            {"type": "text", "id": "heading", "label": "Heading"},
            {"type": "color", "id": "background", "label": "Background"},
            {"type": "url", "id": "cta_link", "label": "Link"},
            {
                "type": "repeater",
                "id": "testimonials",
                "fields": [
                    {"type": "text", "id": "quote", "label": "Quote"},
                    {"type": "url", "id": "avatar", "label": "Avatar"},
                ],
            },
        ]

    async def test_only_prose_keys_are_treated_as_translatable(self):
        """A colour, a URL and an icon name sit beside the heading. Translating one would
        break the page rather than localize it, so the section reads its template's schema
        instead of guessing from the value."""
        keys = self.Section.translatable_setting_keys(self.schema)
        self.assertEqual(keys, {"heading", "quote"})

    async def test_the_settings_column_carries_the_overlay(self):
        self.assertIn("settings_data", self.Section._translatable_json_fields)
        self.assertIn(TRANSLATIONS_FIELD, self.Section._fields)
        self.assertNotIn(
            "settings_data",
            self.Section._translatable_fields,
            "a JSON field must not join the automatic overlay — only the model knows which "
            "of its leaves hold prose",
        )

    async def test_a_repeater_row_translates_independently(self):
        """Two testimonials are two rows, and each has its own path — so translating the
        first cannot reach the second."""
        from fullfinity.engine.field_translation import overlay_json

        blob = {
            "settings_data.heading": {"de": self.GERMAN},
            "settings_data.testimonials.0.quote": {"de": "Hervorragend"},
        }
        value = {
            "heading": self.ENGLISH,
            "background": "#f5f5f5",
            "cta_link": "/pricing",
            "testimonials": [
                {"quote": "Incredible support team.", "avatar": "/a.png"},
                {"quote": "The best investment we've made.", "avatar": "/b.png"},
            ],
        }
        keys = self.Section.translatable_setting_keys(self.schema)

        with self.reading_in("de"):
            out = overlay_json(blob, "settings_data", value, keys)

        self.assertEqual(out["heading"], self.GERMAN)
        self.assertEqual(out["testimonials"][0]["quote"], "Hervorragend")
        self.assertEqual(
            out["testimonials"][1]["quote"],
            "The best investment we've made.",
            "translating one repeater row leaked onto the next",
        )
        self.assertEqual(out["background"], "#f5f5f5", "a colour was translated")
        self.assertEqual(out["cta_link"], "/pricing", "a URL was translated")

    async def test_the_source_language_returns_the_stored_settings(self):
        from fullfinity.engine.field_translation import overlay_json

        blob = {"settings_data.heading": {"de": self.GERMAN}}
        value = {"heading": self.ENGLISH}
        out = overlay_json(blob, "settings_data", value, {"heading"}, "en")
        self.assertEqual(out["heading"], self.ENGLISH)

    async def test_two_sections_with_the_same_words_translate_independently(self):
        """The failure the shared, text-keyed catalog had, in the place it hurt most: every
        "Get Started" button on a site shared one translation."""
        from fullfinity.engine.field_translation import overlay_json

        shared = {"heading": "Get Started"}
        translated = overlay_json(
            {"settings_data.heading": {"de": "Jetzt starten"}},
            "settings_data", shared, {"heading"}, "de",
        )
        untouched = overlay_json({}, "settings_data", shared, {"heading"}, "de")

        self.assertEqual(translated["heading"], "Jetzt starten")
        self.assertEqual(
            untouched["heading"],
            "Get Started",
            "a section with no translation of its own picked up another section's",
        )

    def reading_in(self, code):
        class _Ctx:
            def __enter__(_self):
                _self.token = language_ctx.set(code)
                return _self

            def __exit__(_self, *exc):
                language_ctx.reset(_self.token)

        return _Ctx()
