# SPDX-License-Identifier: Apache-2.0
"""Per-record translated field values: the overlay never becomes the source.

A `translate=True` field keeps its value where it always was and gains a per-language
overlay in one JSON column beside it, keyed by the record and the field
(`engine/field_translation.py`). Two properties everything else rests on:

1. **One record's translation never affects another's.** Storage is per row.
2. **Writing a translation never overwrites the source.** The source stays in its own
   column, a translation is only ever an entry in the row's `translations` blob, and there
   is deliberately no rule that turns an ordinary edit into a translation based on the
   editor's own interface language.

The second is why the feature exists. What it replaces looked stored values up in the UI
translation catalog, which is keyed by English source TEXT and so cannot tell a caption from
a value: reading a user named "Admin" with Arabic active returned the Arabic word for
"Administration", the edit form held it, saving wrote it, and the English was gone with
nothing to revert to.

`OrmTranslatable.code` exists to keep the other half honest — same type, same model, not
translatable — because no rule over the field TYPE could ever separate a product name from
the barcode declared two lines below it.

Run with:
    ./fullfinity-server -c config.yaml test --module orm_selftest -k TranslatableValues
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import language_ctx
from fullfinity.engine.exceptions import ORMError
from fullfinity.engine.field_translation import (
    TRANSLATIONS_FIELD,
    blob_for_client,
    drop_blob_key,
    merged_blob,
    normalize_blob,
    rename_blob_key,
    value_from_blob,
)
from fullfinity.engine.fields import Char, Integer, Selection, Text
from fullfinity.engine.models import Model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import serialize, serialize_flat_rows


class _ReadingIn:
    """`with self.reading_in("de"):` — read as somebody whose page is in German."""

    def __init__(self, code):
        self.code = code
        self.token = None

    def __enter__(self):
        self.token = language_ctx.set(self.code)
        return self

    def __exit__(self, *exc):
        language_ctx.reset(self.token)


class TranslatableValuesTestCase(TestCase):
    """One record with a German title, one without."""

    GERMAN = "Akustik-Trennwände"
    ENGLISH = "Acoustic Partitions"

    def reading_in(self, code):
        return _ReadingIn(code)

    async def setUp(self):
        self.Model = get_model("OrmTranslatable")
        self.record = (
            await self.Model.create(
                title=self.ENGLISH,
                body="Sound-absorbing office partitions.",
                code="ACOUSTIC-1",
            )
        )[0]
        self.plain = (await self.Model.create(title="Standing Desk", code="DESK-1"))[0]
        await self.record.set_translations({"title": {"de": self.GERMAN}})
        self.record = await self.Model.filter(id=self.record.id).first()


class TestTranslatableValuesStorage(TranslatableValuesTestCase):
    async def test_the_source_column_is_untouched_by_a_translation(self):
        """The point of the whole design, asserted against the row."""
        fresh = await self.Model.filter(id=self.record.id).first()
        self.assertEqual(fresh.title, self.ENGLISH)
        self.assertEqual(fresh.translations, {"title": {"de": self.GERMAN}})

    async def test_a_translation_is_confined_to_its_own_record(self):
        """The failure the shared text-keyed catalog had: one "Chair" renamed every "Chair"."""
        twin = (await self.Model.create(title=self.ENGLISH, code="ACOUSTIC-2"))[0]
        with self.reading_in("de"):
            data = await serialize(twin, fields=["id", "title"])
        self.assertEqual(
            data["title"],
            self.ENGLISH,
            "a translation on one record leaked onto another with the same source text",
        )

    async def test_only_a_model_declaring_a_translatable_field_carries_the_column(self):
        self.assertEqual(self.Model._translatable_fields, ("body", "title"))
        self.assertIn(TRANSLATIONS_FIELD, self.Model._fields)

        control = get_model("OrmUntranslatable")
        self.assertEqual(control._translatable_fields, ())
        self.assertNotIn(
            TRANSLATIONS_FIELD,
            control._fields,
            "a model that can never use the overlay is paying for the column anyway",
        )

    async def test_set_translations_merges_rather_than_replacing(self):
        await self.record.set_translations({"title": {"fr": "Cloisons acoustiques"}})
        fresh = await self.Model.filter(id=self.record.id).first()
        self.assertEqual(
            fresh.translations["title"],
            {"de": self.GERMAN, "fr": "Cloisons acoustiques"},
            "writing one language dropped another — two translators would overwrite each other",
        )

    async def test_an_empty_value_clears_that_language(self):
        await self.record.set_translations({"title": {"de": ""}})
        fresh = await self.Model.filter(id=self.record.id).first()
        self.assertEqual(fresh.translations, {}, "a cleared language left an empty husk behind")
        with self.reading_in("de"):
            self.assertEqual(fresh.translated("title"), self.ENGLISH)

    async def test_a_field_that_is_not_translatable_is_refused(self):
        """`code` is a key, not prose. Saying so beats accepting a write nothing will read."""
        from fullfinity.engine.exceptions import UserError

        with self.assertRaises(UserError):
            await self.record.set_translations({"code": {"de": "ACOUSTIC-1"}})


class TestTranslatableValuesReads(TranslatableValuesTestCase):
    async def test_reading_in_the_translated_language_shows_the_translation(self):
        with self.reading_in("de"):
            data = await serialize(self.record, fields=["id", "title", "body"])
        self.assertEqual(data["title"], self.GERMAN)

    async def test_reading_in_the_source_language_shows_the_source(self):
        data = await serialize(self.record, fields=["id", "title"])
        self.assertEqual(data["title"], self.ENGLISH)

    async def test_a_field_with_no_translation_falls_back_to_the_source(self):
        with self.reading_in("de"):
            data = await serialize(self.record, fields=["id", "title", "body"])
        self.assertEqual(data["body"], "Sound-absorbing office partitions.")

    async def test_a_record_with_no_translations_is_unaffected(self):
        with self.reading_in("de"):
            data = await serialize(self.plain, fields=["id", "title"])
        self.assertEqual(data["title"], "Standing Desk")

    async def test_attribute_access_always_returns_the_source(self):
        """Business logic, comparisons, exports and lookups must never see an overlay."""
        with self.reading_in("de"):
            self.assertEqual(self.record.title, self.ENGLISH)
            self.assertEqual(self.record.translated("title"), self.GERMAN)
            self.assertEqual(self.record.translated("code"), "ACOUSTIC-1")

    async def test_translatable_values_lists_this_records_source_prose(self):
        """"What is there to translate on this record" — the accessor that pairs with
        `set_translations`, so a Translate action never has to walk `_fields` itself.

        Declared translatable fields only: `code` is the same type on the same model and is
        absent, which is the distinction the feature turns on."""
        self.assertEqual(
            self.record.translatable_values(),
            {"title": self.ENGLISH, "body": "Sound-absorbing office partitions."},
        )

    async def test_translatable_values_skips_what_holds_no_text(self):
        """An empty field is nothing to translate — offering it would put a blank row in
        every translation drawer."""
        self.assertEqual(self.plain.translatable_values(), {"title": "Standing Desk"})

    async def test_translatable_values_answers_with_the_source_in_any_language(self):
        """It reports what is THERE to translate, not what the reader currently sees —
        answering with the German would make the drawer offer a translation as its own
        source, and the next save would write it into the source column."""
        with self.reading_in("de"):
            self.assertEqual(self.record.translatable_values()["title"], self.ENGLISH)

    async def test_display_name_follows_the_name_field(self):
        with self.reading_in("de"):
            data = await serialize(self.record, fields=["id", "title", "display_name"])
        self.assertEqual(data["display_name"], self.GERMAN)

    async def test_the_payload_carries_the_source_so_an_editor_can_reach_it(self):
        """The field key holds the DISPLAY value, so the source has to ship beside it —
        otherwise a German list cell has nothing to put in its editor when clicked, and an
        edit seeded from what is on screen writes the German into the source column."""
        with self.reading_in("de"):
            data = await serialize(self.record, fields=["id", "title"])
        self.assertEqual(data["title"], self.GERMAN)
        self.assertEqual(data[TRANSLATIONS_FIELD]["title"]["en"], self.ENGLISH)
        self.assertEqual(data[TRANSLATIONS_FIELD]["title"]["de"], self.GERMAN)

    async def test_a_narrow_read_still_loads_the_overlay(self):
        """`with_fields("title")` must bring the blob: the translation is part of the field,
        and losing it degrades silently — the reader just sees English and nothing says why."""
        record = await self.Model.filter(id=self.record.id).with_fields("id", "title").first()
        with self.reading_in("de"):
            self.assertEqual(record.translated("title"), self.GERMAN)

    async def test_serialize_with_translate_false_returns_the_source(self):
        """An export or an integration asks for the data, not the presentation."""
        with self.reading_in("de"):
            data = await serialize(self.record, fields=["id", "title"], translate=False)
        self.assertEqual(data["title"], self.ENGLISH)

    async def test_the_flat_read_path_agrees_with_serialize(self):
        """The list fast path bypasses the record objects; it must not bypass the overlay.

        It did: it kept looking stored values up in the UI catalog after `serialize()` had
        stopped, so the two paths disagreed for precisely the users translation is for.
        """
        fields = ["id", "title", "display_name"]
        with self.reading_in("de"):
            flat = await serialize_flat_rows(
                self.Model.filter(id=self.record.id), self.Model, fields
            )
            full = await serialize(
                await self.Model.filter(id=self.record.id).with_fields(*fields).first(),
                fields=fields,
            )
        self.assertIsNotNone(flat, "the flat path declined — this test would prove nothing")
        for key in ("title", "display_name"):
            self.assertEqual(flat[0][key], full[key])
        self.assertEqual(flat[0]["title"], self.GERMAN)
        self.assertEqual(flat[0][TRANSLATIONS_FIELD], full[TRANSLATIONS_FIELD])


class TestTranslatableValuesSearchAndSort(TranslatableValuesTestCase):
    async def test_a_search_finds_the_translated_text(self):
        with self.reading_in("de"):
            found = await self.Model.filter(title__icontains="Akustik").all()
        self.assertEqual([r.id for r in found], [self.record.id])

    async def test_a_search_still_finds_the_source_text(self):
        with self.reading_in("de"):
            found = await self.Model.filter(title__icontains="Acoustic").all()
        self.assertIn(self.record.id, [r.id for r in found])

    async def test_a_search_in_the_source_language_ignores_translations(self):
        found = await self.Model.filter(title__icontains="Akustik").all()
        self.assertEqual(len(list(found)), 0)

    async def test_a_negated_search_keeps_untranslated_rows(self):
        """`NOT ILIKE` against a NULL overlay is NULL, and a WHERE that is NULL drops the row
        — so the naive form would silently hide every record that has no translation."""
        with self.reading_in("de"):
            found = await self.Model.filter(title__nicontains="Akustik").all()
        ids = [r.id for r in found]
        self.assertIn(self.plain.id, ids)
        self.assertNotIn(self.record.id, ids)

    async def test_an_exact_match_resolves_against_the_source_only(self):
        """Identity — a record rule, an automation, a barcode, an import key — is not search.
        A translation is a label for a value and must never answer as the value."""
        with self.reading_in("de"):
            by_german = await self.Model.filter(title=self.GERMAN).all()
            by_english = await self.Model.filter(title=self.ENGLISH).all()
        self.assertEqual(len(list(by_german)), 0)
        self.assertIn(self.record.id, [r.id for r in by_english])

    async def test_a_search_on_a_field_that_is_not_translatable_is_unchanged(self):
        with self.reading_in("de"):
            found = await self.Model.filter(code__icontains="ACOUSTIC").all()
        self.assertEqual([r.id for r in found], [self.record.id])

    async def test_sorting_follows_the_reader_language(self):
        """A German list ordered by the English name is the wrong list — the order has to
        match what is on screen.

        The German deliberately sorts on the OTHER side of the other rows ("Zwischenwände"
        last, "Acoustic Partitions" first), because a translation that sorts in the same
        place as its source proves nothing about which value the database ordered on.
        """
        await self.record.set_translations({"title": {"de": "Zwischenwände"}})
        middle = (await self.Model.create(title="Bookcase", code="BOOK-1"))[0]
        ids = [self.record.id, self.plain.id, middle.id]

        english = await self.Model.filter(id__in=ids).order_by("title ASC").all()
        self.assertEqual(
            [r.id for r in english],
            [self.record.id, middle.id, self.plain.id],
            "Acoustic Partitions, Bookcase, Standing Desk",
        )

        with self.reading_in("de"):
            german = await self.Model.filter(id__in=ids).order_by("title ASC").all()
        self.assertEqual(
            [r.id for r in german],
            [middle.id, self.plain.id, self.record.id],
            "Bookcase, Standing Desk, Zwischenwände — the order the reader sees",
        )

    async def test_an_untranslated_row_sorts_on_its_source(self):
        """The fallback has to be inside the ORDER BY, not a second pass: a NULL overlay would
        otherwise sort every untranslated row together at one end of the list."""
        await self.record.set_translations({"title": {"de": "Zwischenwände"}})
        ids = [self.record.id, self.plain.id]
        with self.reading_in("de"):
            rows = await self.Model.filter(id__in=ids).order_by("title ASC").all()
        self.assertEqual(
            [r.id for r in rows],
            [self.plain.id, self.record.id],
            "Standing Desk (untranslated, sorted on its source) before Zwischenwände",
        )


class TestTranslatableValuesDeclaration(TestCase):
    """The declaration is refused wherever the engine could not honour it — at import,
    because every one of these reads correctly and writes wrongly."""

    def _refuses(self, name, field):
        with self.assertRaises(ORMError):
            type(
                f"OrmTranslateProbe{name.title().replace('_', '')}",
                (Model,),
                {"_verbose_name": "Probe", "__module__": __name__, name: field},
            )

    async def test_a_type_that_holds_no_prose_has_no_such_option(self):
        """Louder than a gate: the kwarg does not exist, so it is a TypeError at import."""
        with self.assertRaises(TypeError):
            Integer(translate=True)
        with self.assertRaises(TypeError):
            # A Selection's stored value IS its label, localized at display time.
            Selection(choices=["Draft"], translate=True)

    async def test_a_mirror_of_another_models_field_is_refused(self):
        """Its value belongs to the record at the far end, and so do its translations."""
        self._refuses("mirror", Char(related_field="parent__name", store=True, translate=True))

    async def test_a_unique_field_is_refused(self):
        """Lookups resolve against the source column, so a translated key could never match."""
        self._refuses("code", Char(unique=True, translate=True))

    async def test_a_computed_field_is_refused(self):
        """An overlay on a derived value is overwritten by the next recompute."""
        self._refuses("derived", Char(store=False, calculate="_x", translate=True))

    async def test_declaring_one_adds_the_column_and_declaring_none_does_not(self):
        plain = type(
            "OrmTranslateProbePlain",
            (Model,),
            {"_verbose_name": "Probe", "__module__": __name__, "code": Char()},
        )
        self.assertEqual(plain._translatable_fields, ())
        self.assertNotIn(TRANSLATIONS_FIELD, plain._fields)

        content = type(
            "OrmTranslateProbeContent",
            (Model,),
            {
                "_verbose_name": "Probe",
                "__module__": __name__,
                "code": Char(),
                "label": Char(translate=True),
                "story": Text(translate=True),
            },
        )
        self.assertEqual(content._translatable_fields, ("label", "story"))
        self.assertIn(TRANSLATIONS_FIELD, content._fields)


class TestTranslationBlobRules(TestCase):
    """The blob helpers the serializer and the schema-change replay both stand on."""

    async def test_a_malformed_blob_reads_as_empty_rather_than_raising(self):
        """A row written before the column existed, or a hand-edited import. Reading a record
        must never be what a malformed blob breaks."""
        for junk in (None, "text", 7, [], {"title": "not a dict"}):
            self.assertEqual(normalize_blob(junk), {})

    async def test_an_empty_translation_counts_as_absent(self):
        """So the field falls back to the source. Treating "" as a real value makes an
        accidental clear indistinguishable from a deliberate one, and blanks a name for a
        whole language with nothing to show that it happened."""
        self.assertIsNone(value_from_blob({"title": {"de": ""}}, "title", "de"))
        self.assertEqual(value_from_blob({"title": {"de": "Neu"}}, "title", "de"), "Neu")

    async def test_the_source_language_is_never_stored_in_the_blob(self):
        with self.assertRaises(ValueError):
            merged_blob({}, {"title": {"en": "Acoustic Partitions"}})

    async def test_a_rename_carries_the_key(self):
        """Translations are keyed by the field NAME inside the blob, so a rename that moved
        only the column would orphan every translation of that field — silently, and only on
        the first rename after this shipped."""
        blob = {"old_name": {"de": "Alt"}, "other": {"de": "X"}}
        self.assertEqual(
            rename_blob_key(blob, "old_name", "new_name"),
            {"other": {"de": "X"}, "new_name": {"de": "Alt"}},
        )

    async def test_a_rename_onto_an_existing_key_keeps_the_current_one(self):
        blob = {"old_name": {"de": "Alt"}, "new_name": {"de": "Neu"}}
        self.assertEqual(rename_blob_key(blob, "old_name", "new_name")["new_name"]["de"], "Neu")

    async def test_a_delete_drops_the_key(self):
        """Left behind, the blob accumulates keys nothing reads — and a later field reusing
        the name would inherit the dead one's translations."""
        self.assertEqual(
            drop_blob_key({"gone": {"de": "X"}, "kept": {"de": "Y"}}, "gone"),
            {"kept": {"de": "Y"}},
        )

    async def test_the_client_blob_carries_the_source_language(self):
        self.assertEqual(
            blob_for_client({"title": {"de": "Neu"}}, {"title": "New", "body": ""}),
            {"title": {"de": "Neu", "en": "New"}},
        )


class TestTranslationsSurviveDuplication(TranslatableValuesTestCase):
    async def test_a_duplicate_carries_the_translations(self):
        """It carries the source values the translations belong to, so it carries those too —
        otherwise a duplicated product silently reads English for every language."""
        copy_record = await self.record.clone()
        fresh = await self.Model.filter(id=copy_record.id).first()
        self.assertEqual(fresh.translations, {"title": {"de": self.GERMAN}})

    async def test_the_copy_does_not_share_the_originals_blob(self):
        """A shallow copy would hand both records one dict: editing either changes both in
        memory, and the dirty tracker — diffing against a snapshot of that same object — sees
        no change and persists neither."""
        copy_record = await self.record.clone()
        await copy_record.set_translations({"title": {"de": "Kopie"}})
        original = await self.Model.filter(id=self.record.id).first()
        self.assertEqual(original.translations["title"]["de"], self.GERMAN)
