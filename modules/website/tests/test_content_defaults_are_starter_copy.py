# SPDX-License-Identifier: Apache-2.0
"""A section's CONTENT default is starter copy, not a render-time fallback.

`schema defaults < default_settings < what the page stored` is right for configuration: the page
did not choose a density, so the section's choice stands, and that stays true forever.

It is wrong for words. A page that leaves a heading blank used to render whichever sentence the
section shipped with — and that sentence was written for whatever page the section was first built
from, so copy walked between pages. Both times it happened on the marketing site, a person reading
the page found it and nothing else did:

  * `/industries` opened with "The principles we build by." — the about page's line.
  * `/try` carried "From apply to earning, in four steps." above its three steps — the partner
    program's line.

So a schema entry may declare `content: true`, and then its default is applied at INSERT (seeded
onto the page, where an editor sees it and owns it) and never at render. Unset content renders as
unset, which is what unset means.

Run: ./fullfinity-server -c config.yaml test --module website -k content_defaults
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.website.routes.web_website import (
    content_setting_keys,
    merge_section_settings,
)


class _Template:
    """The two fields the merge reads, without needing a saved record."""

    def __init__(self, schema, default_settings):
        self.schema = schema
        self.default_settings = default_settings


_SCHEMA = [
    {"type": "text", "id": "heading", "label": "Heading", "content": True},
    {"type": "textarea", "id": "body", "label": "Body", "content": True, "default": "Ships blank"},
    {"type": "switch", "id": "tinted", "label": "Tinted", "default": True},
    {"type": "select", "id": "layout", "label": "Layout", "default": "cards"},
    {
        "type": "repeater",
        "id": "items",
        "label": "Items",
        "fields": [
            {"type": "text", "id": "title", "label": "Title", "content": True},
            {"type": "color", "id": "colour", "label": "Colour"},
        ],
    },
]


class TestContentDefaultsAreStarterCopy(TestCase):
    def test_content_keys_are_read_from_the_schema_including_repeaters(self):
        self.assertEqual(
            {"heading", "body", "title"},
            content_setting_keys(_SCHEMA),
            "a repeater's own fields hold copy too — a card's title is as much prose as a "
            "section's heading",
        )

    async def test_a_page_does_not_inherit_content_it_never_set(self):
        template = _Template(_SCHEMA, {"heading": "The principles we build by.", "layout": "rule"})
        settings = merge_section_settings(template, {"tinted": False})

        self.assertNotIn(
            "heading", settings,
            "the page set no heading, so it must render none — inheriting the section's own is "
            "how one page's copy appeared on another",
        )
        self.assertNotIn("body", settings, "a schema-level content default is a default too")

    async def test_configuration_still_falls_back(self):
        """The other half: a switch or a layout the page never chose keeps the section's answer."""
        template = _Template(_SCHEMA, {"layout": "rule"})
        settings = merge_section_settings(template, {})

        self.assertTrue(settings["tinted"], "a schema-declared switch default must still apply")
        self.assertEqual("rule", settings["layout"], "a shipped configuration default must apply")

    async def test_what_the_page_stored_always_wins(self):
        template = _Template(_SCHEMA, {"heading": "Shipped", "layout": "cards"})
        settings = merge_section_settings(template, {"heading": "Mine", "layout": "rule"})

        self.assertEqual("Mine", settings["heading"])
        self.assertEqual("rule", settings["layout"])

    async def test_adding_a_section_seeds_its_starter_copy_onto_the_page(self):
        """Insert is where a content default belongs: the editor sees it and can edit it.

        Without this the change above would simply make every new section render empty, which
        trades one silent wrong for another.
        """
        Template = get_model("WebsiteSectionTemplate")
        Page = get_model("WebPage")
        Section = get_model("WebPageLayout")

        template = await Template.create(
            identifier="test_starter_copy_section",
            name="Starter Copy",
            category="Content",
            template="<div>{{ settings.heading }}</div>",
            schema=_SCHEMA,
            default_settings={"heading": "Say something here", "layout": "cards"},
        )
        site = await get_model("Website").filter(active=True).order_by("id ASC").first()
        page = await Page.create(
            name="Starter Copy Page", slug="test-starter-copy", website=site.id
        )

        section = await Section.create_from_template(
            template.identifier if hasattr(template, "identifier") else "test_starter_copy_section",
            page_id=page[0].id if hasattr(page, "__getitem__") else page.id,
        )

        stored = section.settings_data or {}
        self.assertEqual(
            "Say something here", stored.get("heading"),
            "the shipped starter copy must land ON the page, so the editor owns it from the "
            "start rather than seeing text no record holds",
        )
        self.assertEqual(
            "Ships blank", stored.get("body"),
            "a content default declared on the schema entry is starter copy too",
        )
