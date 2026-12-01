# SPDX-License-Identifier: Apache-2.0
"""The language picker names each language in the language it is offering.

A picker is the one list somebody reads BEFORE the interface speaks their language, so
naming the entries in English is circular: finding "Arabic" in it takes enough English to
know that is what your language is called in English. Every entry therefore leads with its
endonym — العربية, Deutsch, Français — and keeps the English name in parentheses for the admin
enabling languages, who may not read the script.

Fixture for schema-change 27 (`backfill_language_native_names`), which fills the field on
databases that predate it: `apply_once` seed records are never re-imported, so an existing
install would otherwise keep an all-English picker forever.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_language_native_names
"""

from pathlib import Path

import yaml

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.context import include_archived_ctx
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import serialize
from fullfinity.modules.core.migrations import (
    LANGUAGE_NATIVE_NAMES,
    backfill_language_native_names,
)

_SEED = Path(__file__).resolve().parents[1] / "data" / "languages.yaml"


def _seeded_rows():
    return yaml.safe_load(_SEED.read_text(encoding="utf-8"))


class TestSeedCarriesEveryEndonym(TestCase):
    async def test_every_shipped_language_has_a_native_name(self):
        missing = [r["code"] for r in _seeded_rows() if not (r.get("native_name") or "").strip()]
        self.assertEqual(missing, [], "shipped languages with no endonym")

    async def test_the_migration_map_matches_the_seed_exactly(self):
        """Two sources for the same fact — a new database and an upgraded one must agree."""
        seeded = {r["code"]: r["native_name"] for r in _seeded_rows()}
        self.assertEqual(seeded, LANGUAGE_NATIVE_NAMES)

    async def test_non_latin_languages_are_not_named_in_latin_script(self):
        """The whole point: Arabic must NOT read "Arabic"."""
        seeded = {r["code"]: r["native_name"] for r in _seeded_rows()}
        for code in ("ar",):
            native = seeded[code]
            self.assertFalse(
                native.isascii(),
                f"{code} is named {native!r} — an all-ASCII endonym means it is still English",
            )


class TestDisplayName(TestCase):
    """What a picker actually renders for a Language.

    `display_name` is read as an ATTRIBUTE, not called — the ORM exposes the method's
    result on the record, which is what every picker and breadcrumb reads.
    """

    async def _language(self, code):
        with elevate():
            return await get_model("Language").filter(code=code).include_archived().first()

    async def test_endonym_leads_english_follows(self):
        arabic = await self._language("ar")
        self.assertEqual(arabic.display_name, "العربية (Arabic)")

    async def test_a_language_named_the_same_in_both_is_not_doubled(self):
        """"English (UK) (English (UK))" would be absurd."""
        british = await self._language("en-GB")
        self.assertEqual(british.display_name, "English (UK)")

    async def test_a_language_with_no_endonym_falls_back_to_its_name(self):
        """A customer-created language has no endonym and must still render."""
        with elevate():
            created = await get_model("Language").create(
                name="Klingon", code="tlh", native_name=None
            )
        self.assertEqual(created[0].display_name, "Klingon")


class TestPickerPayload(TestCase):
    """The dropdown's ACTUAL path: `name_search` → `serialize` → `{id, display_name}`.

    Worth pinning at this level rather than on the record, because `display_name` is a
    field the engine computes (`store=False, calculate="get_display_name"`) — the label a
    picker shows is produced by that compute, and `name_search` calls it per record.
    """

    async def _labels(self, term):
        # `name_search` matches only ACTIVE records, and `active` is what enables a language
        # — so a stock database has one. That scoping is right (an unenabled language must
        # not be assignable), and it is orthogonal to what these assert, which is the
        # matching and the label. `include_archived_ctx` is the opt-in the base documents.
        token = include_archived_ctx.set(True)
        try:
            with elevate():
                found = await get_model("Language").name_search(term=term, limit=50)
                return [row["display_name"] for row in await serialize(found)]
        finally:
            include_archived_ctx.reset(token)

    async def test_the_dropdown_offers_the_endonym(self):
        self.assertIn("العربية (Arabic)", await self._labels("Arabic"))

    async def test_only_enabled_languages_are_offered(self):
        """The scoping above, pinned rather than assumed: a language nobody enabled must
        not be assignable to a user."""
        with elevate():
            found = await get_model("Language").name_search(term="German", limit=50)
        self.assertEqual([r.code for r in found], [])

    async def test_the_dropdown_can_be_searched_in_the_language_itself(self):
        """The half that makes the endonym usable: typing it has to find it."""
        self.assertIn("العربية (Arabic)", await self._labels("العربية"))
        self.assertIn("Deutsch (German)", await self._labels("Deutsch"))
        self.assertIn("Français (Canada) (French (Canada))", await self._labels("Français"))

    async def test_a_code_still_finds_its_language(self):
        """An admin thinks in "pt-BR"."""
        self.assertIn("Português (Brasil) (Portuguese (Brazil))", await self._labels("pt-BR"))


class TestBackfillMigration(TestCase):
    """Schema-change 27 — the upgrade path for databases that predate the field."""

    async def test_it_fills_an_empty_endonym(self):
        german = await self._german()
        await german.update(native_name=None)

        await backfill_language_native_names(self.env)

        self.assertEqual((await self._german()).native_name, "Deutsch")

    async def test_it_never_overwrites_an_edited_name(self):
        """Somebody who renamed a language owns that name."""
        german = await self._german()
        await german.update(native_name="Deutsch (Schweiz)")

        await backfill_language_native_names(self.env)

        self.assertEqual((await self._german()).native_name, "Deutsch (Schweiz)")
        await (await self._german()).update(native_name="Deutsch")

    async def test_it_leaves_a_language_we_do_not_ship_alone(self):
        with elevate():
            created = await get_model("Language").create(name="Interlingua", code="ia")

        await backfill_language_native_names(self.env)

        with elevate():
            # `active` IS the archived flag, and a new language defaults to inactive —
            # without include_archived the row it just created reads back as missing.
            refetched = (
                await get_model("Language").filter(id=created[0].id).include_archived().first()
            )
        self.assertFalse((refetched.native_name or "").strip())

    async def _german(self):
        with elevate():
            return await get_model("Language").filter(code="de").include_archived().first()
