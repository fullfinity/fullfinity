# SPDX-License-Identifier: Apache-2.0
"""A section's schema `default:` must reach the render, not just the editor's panel.

A section template declares its settings in `schema`, and an entry may carry a `default:`. Chrome
has always materialised those (`resolve_chrome_settings`, added after four shipped headers lost
their `sticky` setting). Sections never did: `_render_block` merged only
`default_settings < user_settings < draft_settings`, so a switch whose default lived in its schema
entry was ABSENT at render and read as off — while the editor's panel showed it ticked.

The base blog listing is the clearest casualty. It declares eight switches this way
(`show_header`, `show_date`, `show_excerpt`, `show_categories`, …) and ships no
`default_settings`, so on any page with nothing stored it dropped its own heading, dates,
excerpts and category links. What a customer saw was a bare grid of titles — not a design
decision, a defect that made the design invisible. Nothing raised, and the panel looked right.

Sections and chrome now share ONE merge (`merge_section_settings`), which is also where content
defaults are filtered out — see `test_content_defaults_are_starter_copy`. This test asserts what
that merge DOES rather than how the file is written: its first version matched the merge's source
text with a regex, so unifying the two implementations failed it while the behaviour it protects
was intact.

Run: ./fullfinity-server -c config.yaml test --module website -k schema_defaults_apply
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.website.routes.web_website import (
    merge_section_settings,
    resolve_chrome_settings,
)


class _Template:
    """The two fields the merge reads, without needing a saved record."""

    def __init__(self, schema, default_settings=None):
        self.schema = schema
        self.default_settings = default_settings or {}


class TestSectionSchemaDefaultsApply(TestCase):
    async def test_a_schema_default_reaches_the_render(self):
        """The bug this file exists for: a switch whose only default is on its schema entry."""
        template = _Template([{"type": "switch", "id": "show_header", "default": True}])

        settings = merge_section_settings(template, {})

        self.assertTrue(
            settings.get("show_header"),
            "a setting whose only default lives in its schema entry is absent at render and "
            "reads as off — while the editor's panel shows it ticked",
        )

    async def test_schema_defaults_sit_beneath_everything_else(self):
        """And the ORDER: a stored choice and a draft must each still win, or a declared default
        starts overriding a decision someone actually made. A template's sample text is not a
        layer at all: a section was created with it and stores it (see `merge_section_settings`)."""
        template = _Template(
            [
                {"type": "switch", "id": "a", "default": True},
                {"type": "switch", "id": "b", "default": True},
                {"type": "switch", "id": "c", "default": True},
            ],
            {"a": False},
        )

        settings = merge_section_settings(template, {"b": False}, {"c": False})

        self.assertTrue(
            settings["a"], "sample text is never read at render, so the setting default applies"
        )
        self.assertFalse(settings["b"], "a stored choice must beat both")
        self.assertFalse(settings["c"], "a draft being previewed must beat all three")

    async def test_chrome_and_sections_resolve_the_same_way(self):
        """One implementation, because the two had drifted before: chrome materialised schema
        defaults for years while sections did not."""
        template = _Template([{"type": "switch", "id": "sticky", "default": True}])

        self.assertEqual(
            merge_section_settings(template, {}),
            resolve_chrome_settings(template, {}),
        )

    async def test_a_shipped_section_relying_on_schema_defaults_still_has_them(self):
        """The condition that made this bug reachable, asserted against real records.

        Not a hypothetical: at least one shipped section declares a `default:` in its schema and
        nothing in `default_settings`. While such a section exists, the merge above is what makes
        it render as designed — so this test states plainly that the situation is real, and fails
        loudly if someone "fixes" it by copying defaults around instead.
        """
        SectionTemplate = get_model("WebsiteSectionTemplate")
        templates = await SectionTemplate.filter().all()
        self.assertTrue(templates, "no section templates installed — the audit would be vacuous")

        relying = []
        for template in templates:
            schema_defaults = {
                entry["id"]
                for entry in (template.schema or [])
                if isinstance(entry, dict) and "id" in entry and "default" in entry
            }
            shipped = set(template.default_settings or {})
            missing = schema_defaults - shipped
            if missing:
                relying.append(f"{template.identifier}: {sorted(missing)}")

        self.assertTrue(
            relying,
            "no shipped section declares a schema default it does not also ship in "
            "`default_settings`. If that is now genuinely true the merge is still correct to "
            "keep, but this test no longer proves anything — replace it with a fixture.",
        )
