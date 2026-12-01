# SPDX-License-Identifier: Apache-2.0
"""Correcting the base's SCHEMA reaches the themes that inherit it.

A theme that ships only markup inherits the base's field list, and inheritance runs when a
record is WRITTEN. The importer does not rewrite an entry whose YAML is unchanged, so a theme
is not re-resolved just because the base changed — the base has to push.

That push existed for `default_settings` and not for `schema`, which is the half a merchant
reads: the base was corrected to say a hero background takes "a YouTube, Vimeo or direct
.mp4/.webm link", while the pack the site actually rendered kept telling them "a direct .mp4
or .webm file. A YouTube or Vimeo link will not play here" — describing behaviour the product
no longer had. It survived four `-u all` runs, because nothing about the theme's own YAML had
changed since the day it took its copy.

Run with:
    ./fullfinity-server -c config.yaml test --module website -k SchemaReachesInheritingThemes
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestSchemaReachesInheritingThemes(TestCase):
    async def _base_and_inheritor(self, identifier="hero_centered"):
        Template = get_model("WebsiteSectionTemplate")
        Module = get_model("Module")
        base_module = await Module.filter(identifier="website").first()
        base = await Template.filter(identifier=identifier, source_module=base_module.id).first()
        if not base or not base.schema:
            return None, None, None

        themed = await Template.create(
            identifier=identifier,
            name="Themed copy",
            template="<section></section>",
            source_module=None,
        )
        return base, themed[0], Template

    async def test_a_corrected_base_schema_reaches_an_inheriting_theme(self):
        base, themed, Template = await self._base_and_inheritor()
        if not base:
            self.skipTest("base hero ships no schema")

        # The stale state: took its copy at install, base corrected since. Written through
        # `super()` semantics via the flag so it stays flagged as inheriting — which is what
        # a real theme record looks like.
        await Template.update([themed], schema=[{"id": "heading", "type": "text"}])
        await Template.update([themed], schema_inherited=True)

        # Correcting the base is what has to carry.
        corrected = [dict(entry) for entry in base.schema]
        corrected[0] = dict(corrected[0], info="CORRECTED")
        await Template.update([base], schema=corrected)

        reloaded = await Template.filter(id=themed.id).first()
        self.assertEqual(
            reloaded.schema, corrected,
            "an inheriting theme kept a schema the base has since corrected — the merchant "
            "reads the THEME's copy, so they are told about behaviour the product no longer has",
        )
        self.assertTrue(
            reloaded.schema_inherited,
            "pushing a value must not read as the theme declaring a schema of its own, or it "
            "opts out of every future correction",
        )

    async def test_a_theme_that_declares_its_own_schema_is_not_overwritten(self):
        """The flag is the whole discriminator: a declared schema is the theme's decision."""
        base, themed, Template = await self._base_and_inheritor()
        if not base:
            self.skipTest("base hero ships no schema")

        own = [{"id": "heading", "type": "text", "label": "Mine"}]
        await Template.update([themed], schema=own)   # declaring one clears the flag
        reloaded = await Template.filter(id=themed.id).first()
        self.assertFalse(reloaded.schema_inherited)

        corrected = [dict(entry) for entry in base.schema]
        corrected[0] = dict(corrected[0], info="CORRECTED")
        await Template.update([base], schema=corrected)

        reloaded = await Template.filter(id=themed.id).first()
        self.assertEqual(reloaded.schema, own, "a theme's own schema is not ours to replace")
