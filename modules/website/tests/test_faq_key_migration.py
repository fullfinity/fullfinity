# SPDX-License-Identifier: Apache-2.0
"""Fixture for `restore_stranded_faq_items`, and the rule it exists to enforce.

A schema field's `id` is a STORAGE KEY, not a design decision. It is the only reason a
page's `settings_data` survives a theme switch, so it belongs to the shared vocabulary.
What a theme genuinely owns is what the user sees: the `label`, which fields it offers at
all, and the markup.

The base module declared the repeater as `items` while its own template looped over
`settings.questions` — the editor saved to one key and the markup read another, so a
base-themed FAQ rendered empty whatever was typed in. All three themes were self-consistent
on `questions`; the base schema was the outlier, and it is now corrected.

`items` is a bad key here anyway: `settings` is a dict, so `settings.items` in Jinja
resolves to the dict's `items` METHOD, and the section dies with
"'builtin_function_or_method' object is not iterable".

Run: ./fullfinity-server -c config.yaml test --module website -k faq_key
"""

import yaml
from pathlib import Path

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.website.migrations import restore_stranded_faq_items

_MODULES = Path(__file__).resolve().parents[2]


def _faq_schema_ids(module: str) -> list:
    """The FAQ's field ids as the module serves them. A theme that ships the markup but no
    `schema:` inherits the base's (`_inherit_schema_from_base`), so it is answered with the base's
    ids — reading the theme's file alone took the right way to keep the key for a renamed one."""
    path = _MODULES / module / "templates" / "section_templates.yaml"
    for record in yaml.safe_load(path.read_text()) or []:
        if record.get("identifier") == "faq":
            if not record.get("schema") and module != "website":
                return _faq_schema_ids("website")
            return [f.get("id") for f in record.get("schema") or []]
    return []


class TestFaqKeyVocabulary(TestCase):
    def test_every_theme_uses_the_shared_key_for_the_faq_repeater(self):
        """Themes may relabel and may add fields; they may not rename the storage key."""
        base = _faq_schema_ids("website")
        self.assertIn("questions", base)
        for theme in ("website_crisp_theme", "website_business_theme", "website_obsidian_theme"):
            ids = _faq_schema_ids(theme)
            self.assertIn(
                "questions", ids,
                f"{theme} does not use the shared 'questions' key for the FAQ repeater — a "
                f"renamed key strands every existing FAQ on theme switch. To change the "
                f"wording, set `label` instead.",
            )
            self.assertNotIn("items", ids, f"{theme} declares the key the template cannot read")


class TestRestoreStrandedFaqItems(TestCase):
    async def _section(self, settings):
        Page = get_model("WebPage")
        Section = get_model("WebPageLayout")
        site = await get_model("Website").filter(active=True).order_by("id ASC").first()
        page, _ = await Page.get_or_create(
            slug="faq-migration-test",
            defaults={"name": "FAQ Test", "website": site.id},
        )
        # A row stored before sections took their sample text: created with no template, then
        # pointed at the FAQ without writing its settings, so it holds exactly `settings`.
        created = await Section.create(page=page.id, settings_data=settings, order=1)
        await Section.update(created, template_identifier="faq")
        return created

    async def test_moves_content_to_the_shared_key(self):
        entries = [{"question": "Do you ship?", "answer": "Yes."}]
        section = await self._section({"heading": "FAQ", "items": entries})

        await restore_stranded_faq_items(self.env)

        Section = get_model("WebPageLayout")
        reloaded = await Section.filter(id=section[0].id).first()
        self.assertEqual(reloaded.settings_data.get("questions"), entries)
        self.assertNotIn("items", reloaded.settings_data)
        self.assertEqual(reloaded.settings_data.get("heading"), "FAQ", "other settings altered")

    async def test_never_overwrites_content_already_on_the_shared_key(self):
        """A site holding both keys keeps what the current vocabulary already reads."""
        current = [{"question": "Current", "answer": "Kept."}]
        stale = [{"question": "Stale", "answer": "Ignored."}]
        section = await self._section({"questions": current, "items": stale})

        await restore_stranded_faq_items(self.env)

        Section = get_model("WebPageLayout")
        reloaded = await Section.filter(id=section[0].id).first()
        self.assertEqual(reloaded.settings_data.get("questions"), current)

    async def test_is_a_no_op_with_nothing_to_restore(self):
        """Replayed once per database via the id clock, and a fresh install never had the
        old key — so it must do nothing rather than fail."""
        await self._section({"questions": [{"question": "Q", "answer": "A"}]})
        await restore_stranded_faq_items(self.env)
        await restore_stranded_faq_items(self.env)
