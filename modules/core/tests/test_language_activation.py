# SPDX-License-Identifier: Apache-2.0
"""Enabling a language loads every installed module's catalog — as one set of rows.

Each module extracts the strings it uses, so ordinary words ("Company", "Name",
"Description") sit in several `i18n/<lang>.json` files at once. A translation, though, is
stored once per (language, source string). Handing the raw catalogs to the bulk create
therefore tripped the uniqueness constraint and rolled the whole activation back: ticking
Spanish on the Languages list answered "A record with this combination of Language,
Translation key already exists" and the language stayed off, with no translations loaded.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_language_activation
"""

import json
from collections import Counter
from pathlib import Path

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.models import ValidationError
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.models.language import merge_catalogs


class TestMergeCatalogs(TestCase):
    async def test_shared_string_yields_one_entry_owned_by_the_first_module(self):
        merged = merge_catalogs(
            {
                "core": {"Company": "Empresa", "Name": "Nombre"},
                "crm": {"Company": "Compañía", "Lead": "Cliente potencial"},
            }
        )
        self.assertEqual(
            merged,
            {
                "Company": ("Empresa", "core"),
                "Name": ("Nombre", "core"),
                "Lead": ("Cliente potencial", "crm"),
            },
            "a string in two catalogs must collapse to one entry, kept from the first",
        )

    async def test_shipped_catalogs_really_do_overlap(self):
        """The precondition the collapse exists for — asserted against the real files.

        If this ever stops holding, the overlap has been designed out and the merge is
        dead weight; while it holds, a loader that skips the merge cannot activate.
        """
        modules_path = Path(__file__).parent.parent.parent
        counts = Counter()
        for catalog_file in sorted(modules_path.glob("*/i18n/*.json")):
            counts.update((catalog_file.name, key) for key in json.load(catalog_file.open()))
        shared = [key for key, n in counts.items() if n > 1]
        self.assertTrue(
            shared,
            "expected some source strings to appear in more than one module's catalog",
        )


class TestSourceLanguageGuard(TestCase):
    """What may and may not be written to the English row.

    The guard used to refuse EVERY write to it, which broke more than it protected: an
    additive migration backfills a newly-added required field through `update()`, so adding
    one to this model raised here, left the column NULL on English, and aborted the upgrade
    with a deferred NOT NULL it could never enforce. `grouping` was the field that found it.
    """

    async def _english(self):
        with elevate():
            return await get_model("Language").filter(code="en").include_archived().first()

    async def test_a_format_field_can_be_backfilled(self):
        """The upgrade path: writing an ordinary locale setting must succeed."""
        english = await self._english()
        await english.update(grouping="3;2")
        refreshed = await self._english()
        self.assertEqual(refreshed.grouping, "3;2")
        await refreshed.update(grouping="3")

    async def test_the_code_cannot_be_changed(self):
        english = await self._english()
        with self.assertRaises(ValidationError):
            await english.update(code="en-GB")

    async def test_it_cannot_be_disabled(self):
        """Every catalog is keyed by English text — there is nothing to fall back to."""
        english = await self._english()
        with self.assertRaises(ValidationError):
            await english.update(active=False)

    async def test_an_idempotent_reimport_does_not_raise(self):
        """A data-file re-import writes `active: true` on the row it already set."""
        english = await self._english()
        await english.update(active=True)


class TestLanguageActivationLoadsTranslations(TestCase):
    async def test_activating_arabic_loads_one_row_per_string(self):
        Language = get_model("Language")
        Translation = get_model("Translation")

        arabic = await Language.filter(code="ar").include_archived().first()
        self.assertIsNotNone(arabic, "Arabic ships in the seeded language list")
        # Start from disabled ourselves. Languages ship disabled, but an installed module may
        # rightly enable one — the UAE package's invoices print Arabic labels, so it does — and
        # in a full install this test then found Arabic already on and proved nothing.
        if arabic.active:
            await arabic.update(active=False)
            await Translation.filter(language=arabic.id).delete()
            arabic = await Language.filter(id=arabic.id).include_archived().first()
        self.assertFalse(arabic.active)

        # The bug surfaced here: the create raised and the toggle rolled back.
        await arabic.update(active=True)

        reloaded = await Language.filter(id=arabic.id).first()
        self.assertTrue(reloaded.active, "the language must stay enabled")

        rows = await Translation.filter(language=arabic.id).all()
        self.assertTrue(rows, "activation loads the installed modules' catalogs")
        duplicates = [key for key, n in Counter(row.key for row in rows).items() if n > 1]
        self.assertEqual(duplicates, [], "a source string gets exactly one row per language")

    async def test_reactivating_does_not_duplicate_rows(self):
        """The second pass takes the update branch, not a second insert."""
        Language = get_model("Language")
        Translation = get_model("Translation")

        arabic = await Language.filter(code="ar").include_archived().first()
        await arabic.update(active=True)
        first_pass = await Translation.filter(language=arabic.id).count()

        await arabic.update(active=False)
        await arabic.update(active=True)

        self.assertEqual(
            await Translation.filter(language=arabic.id).count(),
            first_pass,
            "loading the same catalogs again must not add rows",
        )
