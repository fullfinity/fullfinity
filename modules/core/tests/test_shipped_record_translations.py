# SPDX-License-Identifier: Apache-2.0
"""Shipped vocabulary is translated by COPYING it into the record, not by looking it up.

A group called "Access Management", a unit of measure called "Dozen", a module category
called "Sales" — the product ships those records, and their names are words we translate.
But they live in rows, and a record's translation is stored per record
(`engine/field_translation.py`), so enabling a language has to put the shipped translation
where the reader will look for it.

The alternative — resolving a record's value through the shared, English-text-keyed catalog
at read time — is what this design exists to avoid: that table cannot tell a caption from a
value, which is how a user named "Admin" came back as the Arabic word for "Administration".
Copied once into the row, a translation belongs to that record and cannot reach another.

Two properties, and the second is the one that survives upgrades:

1. A SEEDED record (one carrying a module-managed `identifier`) gets the shipped translation.
2. A translation somebody edited is never overwritten by a later load.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k ShippedRecordTranslations
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import language_ctx
from fullfinity.engine.testing import TestCase


class TestShippedRecordTranslations(TestCase):
    async def setUp(self):
        self.Language = get_model("Language")
        self.Translation = get_model("Translation")
        self.Group = get_model("Group")

        self.language = await self.Language.filter(code="ar").first()
        if not self.language:
            self.language = (
                await self.Language.create(code="ar", name="Arabic", direction="rtl")
            )[0]

    async def _catalog(self, source, value):
        existing = await self.Translation.filter(language=self.language.id, source=source).first()
        if existing:
            await existing.update(value=value)
        else:
            await self.Translation.create(
                language=self.language.id, key=source, source=source, value=value
            )

    async def test_a_seeded_record_receives_the_shipped_translation(self):
        source, arabic = "Shipped Vocabulary Probe", "مفردات مشحونة"
        await self._catalog(source, arabic)
        group = (
            await self.Group.create(name=source, identifier="core_shipped_probe")
        )[0]

        await self.language._fill_shipped_record_translations()

        fresh = await self.Group.filter(id=group.id).first()
        self.assertEqual(fresh.name, source, "the source column must not be touched")
        self.assertEqual(fresh.translations.get("name", {}).get("ar"), arabic)
        token = language_ctx.set("ar")
        try:
            self.assertEqual(fresh.translated("name"), arabic)
        finally:
            language_ctx.reset(token)

    async def test_a_user_created_record_is_left_alone(self):
        """No identifier means a person typed it. Its name is data, however it reads —
        this is the "Admin" collision, and the boundary that makes it impossible."""
        source, arabic = "Shipped Vocabulary Probe", "مفردات مشحونة"
        await self._catalog(source, arabic)
        theirs = (await self.Group.create(name=source))[0]

        await self.language._fill_shipped_record_translations()

        fresh = await self.Group.filter(id=theirs.id).first()
        self.assertEqual(fresh.name, source)
        self.assertFalse(
            (fresh.translations or {}).get("name"),
            "a record nobody shipped was given a translation from the shared catalog",
        )

    async def test_an_edited_translation_is_never_overwritten(self):
        """What makes this safe across upgrades: reloading a language re-copies what is
        missing and leaves everything a human has already answered."""
        source = "Shipped Vocabulary Probe"
        await self._catalog(source, "مفردات مشحونة")
        group = (
            await self.Group.create(name=source, identifier="core_shipped_probe_edited")
        )[0]
        await group.set_translations({"name": {"ar": "ترجمة العميل"}})

        await self.language._fill_shipped_record_translations()

        fresh = await self.Group.filter(id=group.id).first()
        self.assertEqual(
            fresh.translations["name"]["ar"],
            "ترجمة العميل",
            "a load overwrote a translation the customer had edited",
        )
