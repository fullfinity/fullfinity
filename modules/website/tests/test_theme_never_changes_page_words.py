# SPDX-License-Identifier: Apache-2.0
"""A theme changes how a site looks, never what it says.

A template's `default_settings` is SAMPLE TEXT: copied into a section, header, footer or mega
menu when it is created, and never read at render. Render fills an unset setting only from its
schema's setting default, which belongs to the shared section and does not depend on the theme.

It used to read the sample text at render. A demo hero that had stored only its picture read
"Build Something Amazing" (the base sample, which its theme inherited) until the theme shipped
sample text of its own, and then read "Move freely, feel at ease, and stay that way." — while
the next page, which had stored its words, kept them. The same mechanism let one page's copy
appear on another on the marketing site (`/industries` opened with the about page's line).

Run: ./fullfinity-server -c config.yaml test --module website -k theme_never_changes
"""

from types import SimpleNamespace

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.website.routes.web_website import merge_section_settings

_SCHEMA = [
    {"type": "text", "id": "heading", "label": "Heading"},
    {"type": "switch", "id": "tinted", "label": "Tinted", "default": True},
    {"type": "select", "id": "layout", "label": "Layout", "default": "cards"},
]
_BUSINESS = {"heading": "Build Something Amazing", "layout": "rule"}
_WELLNESS = {"heading": "Move freely, feel at ease", "layout": "stack"}


def _template(sample):
    return SimpleNamespace(schema=_SCHEMA, default_settings=sample)


class TestThemeNeverChangesPageWords(TestCase):
    async def test_a_page_renders_the_same_words_under_every_theme(self):
        saved = {"heading": "Our clinic", "tinted": False}
        self.assertEqual(
            merge_section_settings(_template(_BUSINESS), saved),
            merge_section_settings(_template(_WELLNESS), saved),
            "the same stored section must render identically whichever theme's copy of the "
            "template is drawn",
        )

    async def test_an_unset_setting_never_shows_a_theme_sample(self):
        settings = merge_section_settings(_template(_WELLNESS), {})
        self.assertNotIn(
            "heading", settings,
            "a heading the section never stored renders blank: filling it from the theme's "
            "sample text is how a theme update rewrote a page",
        )
        self.assertEqual(
            "cards", settings["layout"],
            "an unset option takes the SHARED setting default, not the theme's sample value",
        )
        self.assertTrue(settings["tinted"])

    async def test_what_the_section_stored_always_wins(self):
        settings = merge_section_settings(_template(_BUSINESS), {"heading": "Mine", "layout": "x"})
        self.assertEqual(("Mine", "x"), (settings["heading"], settings["layout"]))

    async def test_adding_a_section_stores_its_sample_text(self):
        """Creation is where sample text belongs: the section owns it from then on."""
        Template = get_model("WebsiteSectionTemplate")
        Page = get_model("WebPage")
        Section = get_model("WebPageLayout")

        await Template.create(
            identifier="test_sample_text_section",
            name="Sample Text",
            category="Content",
            template="<div>{{ settings.heading }}</div>",
            schema=_SCHEMA,
            default_settings={"heading": "Say something here"},
        )
        site = await get_model("Website").filter(active=True).order_by("id ASC").first()
        page = (await Page.create(name="Sample Text Page", slug="test-sample-text", website=site.id))[0]

        section = await Section.create_from_template("test_sample_text_section", page_id=page.id)

        self.assertEqual(
            "Say something here", (section.settings_data or {}).get("heading"),
            "the sample text must land ON the section, since render will never supply it",
        )

    async def test_reset_to_defaults_starts_from_the_sample_text_and_writes_nothing(self):
        """The builder's Reset to defaults used to save `{}`, which rendered a blank section
        once render stopped reading sample text. It asks what a new section would start with."""
        Template = get_model("WebsiteSectionTemplate")
        Page = get_model("WebPage")
        Section = get_model("WebPageLayout")

        await Template.create(
            identifier="test_reset_section",
            name="Reset",
            category="Content",
            template="<div>{{ settings.heading }}</div>",
            schema=_SCHEMA,
            default_settings={"heading": "Say something here"},
        )
        site = await get_model("Website").filter(active=True).order_by("id ASC").first()
        page = (await Page.create(name="Reset Page", slug="test-reset-section", website=site.id))[0]
        section = await Section.create_from_template("test_reset_section", page_id=page.id)
        await section.update(settings_data={"heading": "Edited by the owner"})

        self.assertEqual({"heading": "Say something here"}, await section.starting_settings())
        stored = await Section.filter(id=section.id).first()
        self.assertEqual("Edited by the owner", stored.settings_data["heading"],
                         "asking for the starting settings must not change the section")

    async def test_a_header_taken_on_stores_its_sample_text_and_keeps_the_sites_own(self):
        Template = get_model("WebsiteSectionTemplate")
        Website = get_model("Website")
        header = (await Template.create(
            identifier="test_sample_header",
            name="Sample Header",
            category="Header",
            template="<header>{{ settings.cta_label }}</header>",
            schema=[{"type": "text", "id": "cta_label"}, {"type": "text", "id": "utility_text"}],
            default_settings={"cta_label": "Book a session", "utility_text": "Open daily"},
        ))[0]
        site = await Website.filter(active=True).order_by("id ASC").first()
        await site.update(header_settings={"cta_label": "Call us"})

        await site.update(header_template=header.id)
        site = await Website.filter(id=site.id).first()

        self.assertEqual(
            "Call us", site.header_settings.get("cta_label"),
            "a header the site already labelled keeps its label when the style changes",
        )
        self.assertEqual(
            "Open daily", site.header_settings.get("utility_text"),
            "a setting the site never had takes the new header's sample text, stored",
        )
