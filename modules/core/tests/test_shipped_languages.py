# SPDX-License-Identifier: Apache-2.0
"""The languages the product ships are ONE list, and an upgraded database offers the same.

`fullfinity.engine.i18n.SHIPPED_LANGUAGES` is the list. The seeded Language rows, the
translation CLI and the committed catalogs must all agree with it, and none of them would
raise if it drifted: a seeded row with no catalog is a language that switches on and stays
English; a catalog for a code nothing seeds is never loaded by anyone.

Also the fixture for schema-change 55 (`remove_unshipped_languages`), which deletes the 25
seeded rows earlier releases shipped and this one does not.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_shipped_languages
"""

from pathlib import Path

import yaml

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.i18n import (
    ALIAS_LANGUAGES,
    CATALOG_LANGUAGES,
    SHIPPED_LANGUAGES,
    SOURCE_LANGUAGE,
)
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.migrations import (
    UNSHIPPED_SEEDED_LANGUAGES,
    remove_unshipped_languages,
)

_CORE = Path(__file__).resolve().parents[1]
_SEED = _CORE / "data" / "languages.yaml"
_ROOT = _CORE.parents[2]
_TREES = (
    _ROOT / "fullfinity" / "modules",
    _ROOT / "fullfinity" / "enterprise",
    _ROOT / "custom",
)


class TestOneListOfShippedLanguages(TestCase):
    async def test_the_seed_is_exactly_the_shipped_list(self):
        seeded = [row["code"] for row in yaml.safe_load(_SEED.read_text(encoding="utf-8"))]
        self.assertEqual(len(seeded), len(set(seeded)), "a language is seeded twice")
        self.assertEqual(set(seeded), set(SHIPPED_LANGUAGES))

    async def test_every_alias_mirrors_a_generated_catalog(self):
        """An alias of a base that is not generated would be mirrored from nothing."""
        self.assertEqual(
            {base for base in ALIAS_LANGUAGES.values() if base not in CATALOG_LANGUAGES}, set()
        )
        self.assertNotIn(SOURCE_LANGUAGE, CATALOG_LANGUAGES, "English is the source, not a catalog")

    async def test_every_committed_catalog_is_a_shipped_language(self):
        """A catalog for a code nothing seeds is dead weight nobody can load — which is
        what the partial Spanish (Spain) `es.json` files became when es-419 replaced it."""
        stray = sorted(
            str(catalog.relative_to(_ROOT))
            for tree in _TREES
            if tree.is_dir()
            for catalog in tree.glob("*/i18n/*.json")
            if catalog.stem not in SHIPPED_LANGUAGES
        )
        self.assertEqual(stray, [], "catalogs for languages the product does not ship")

    async def test_the_dropped_list_names_nothing_we_ship(self):
        self.assertEqual(set(UNSHIPPED_SEEDED_LANGUAGES) & SHIPPED_LANGUAGES, set())


class TestRemoveUnshippedLanguages(TestCase):
    """Schema-change 55 — what an existing database meets on upgrade."""

    async def _old_seeded_row(self, code, name):
        """What an earlier release left behind: a seeded row, identifier == code."""
        with elevate():
            return (
                await get_model("Language").create(
                    identifier=code, code=code, name=name, date_format="DD/MM/YYYY"
                )
            )[0]

    async def test_it_deletes_the_rows_and_people_fall_back_to_english(self):
        japanese = await self._old_seeded_row("ja", "Japanese")
        await japanese.update(active=True)
        with elevate():
            await get_model("Translation").create(
                language=japanese.id, key="Save", source="Save", value="保存", module="core"
            )
            user = (
                await get_model("User").create(
                    name="Ja Person", email="ja-person@example.com", language=japanese.id
                )
            )[0]

        await remove_unshipped_languages(self.env)

        with elevate():
            Language = get_model("Language")
            self.assertIsNone(await Language.filter(identifier="ja").include_archived().first())
            self.assertEqual(
                await get_model("Translation").filter(language=japanese.id).count(), 0
            )
            refetched = await get_model("User").filter(id=user.id).first()
        self.assertIsNone(refetched.language_id, "a blank language reads as English")

    async def test_it_leaves_shipped_and_customer_languages_alone(self):
        with elevate():
            Language = get_model("Language")
            # A customer's own language carries a generated identifier, never the bare code.
            custom = (await Language.create(name="Italiano", code="it"))[0]
            before = await Language.filter().include_archived().count()

        await remove_unshipped_languages(self.env)

        with elevate():
            self.assertEqual(await Language.filter().include_archived().count(), before)
            self.assertIsNotNone(await Language.filter(id=custom.id).include_archived().first())
            shipped = {
                row.code for row in await Language.filter(code__in=list(SHIPPED_LANGUAGES))
                .include_archived().all()
            }
        self.assertEqual(shipped, set(SHIPPED_LANGUAGES))

    async def test_it_is_a_no_op_on_a_database_that_never_had_them(self):
        with elevate():
            before = await get_model("Language").filter().include_archived().count()
        await remove_unshipped_languages(self.env)
        with elevate():
            self.assertEqual(
                await get_model("Language").filter().include_archived().count(), before
            )
