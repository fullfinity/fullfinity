# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `hyphenate_shipped_document_number_prefixes` data migration, plus the
static guard that keeps new sequences off the slash.

A document number leaves the app constantly — into URLs, into generated PDF and export
filenames, into e-invoicing payloads, into CSV columns — and a slash has to be escaped or
stripped in every one of them. Hyphen is the separator, everywhere: `SO-2026-00001`.

The seeds are `apply_once` (a numbering scheme belongs to the customer, and a re-appliable
seed would revert their prefix on every module update), so the data files only fix NEW
databases. The hook fixes the existing ones, and only while the prefix still looks exactly
like what we shipped.

Run: ./fullfinity-server -c config.yaml test --module core -k document_number_separator
"""

import pathlib
import re

import yaml

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.migrations import (
    _SHIPPED_SLASH_PREFIXES,
    hyphenate_shipped_document_number_prefixes,
)

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")


def _repo_root():
    return pathlib.Path(__file__).resolve().parents[3].parent


class TestDocumentNumberSeparator(TestCase):
    async def _sequence(self, identifier):
        return await get_model("Sequence").filter(identifier=identifier).first()

    async def _as_an_existing_database(self, identifier, shipped_prefix):
        """Put the row back to what an already-installed database still carries.

        The row exists when the owning module is installed (a full-suite run); in a scoped
        core-only run it isn't, so stand one up. Either way the savepoint rolls it back.
        """
        Sequence = get_model("Sequence")
        row = await self._sequence(identifier)
        if row:
            await row.update(prefix=shipped_prefix)
        else:
            await Sequence.create(
                identifier=identifier, name=identifier, prefix=shipped_prefix,
                next_number=1, size=5,
            )

    async def test_moves_a_slash_prefix_onto_the_hyphen(self):
        await self._as_an_existing_database("sale_order_sequence", "SO/%(year)s/")

        await hyphenate_shipped_document_number_prefixes(self.env)

        row = await self._sequence("sale_order_sequence")
        self.assertEqual(
            row.prefix, "SO-%(year)s-",
            "the slash pattern survived — this database still issues SO/2026/00001",
        )

    async def test_gives_a_separator_less_prefix_one(self):
        """The invoicing sequences shipped with no separator at all: `INV` -> `INV00042`."""
        await self._as_an_existing_database("customer_invoice_seq", "INV")

        await hyphenate_shipped_document_number_prefixes(self.env)

        row = await self._sequence("customer_invoice_seq")
        self.assertEqual(row.prefix, "INV-")

    async def test_the_issued_number_reads_the_new_way(self):
        await self._as_an_existing_database("sale_order_sequence", "SO/%(year)s/")
        await hyphenate_shipped_document_number_prefixes(self.env)

        row = await self._sequence("sale_order_sequence")
        await row.update(reset_frequency="Yearly")
        from datetime import date
        self.assertEqual(await row.generate_sequence(date(2030, 3, 4)), "SO-2030-00001")

    async def test_leaves_a_numbering_scheme_the_customer_has_made_their_own(self):
        """A prefix that isn't ours to rewrite stays exactly as the customer set it."""
        await self._as_an_existing_database("sale_order_sequence", "SO/%(year)s/")
        row = await self._sequence("sale_order_sequence")
        await row.update(prefix="ACME/ORDER/")

        await hyphenate_shipped_document_number_prefixes(self.env)

        row = await self._sequence("sale_order_sequence")
        self.assertEqual(row.prefix, "ACME/ORDER/")

    async def test_runs_clean_a_second_time(self):
        """Replay is once-per-database by id, but a hook still has to be idempotent."""
        await self._as_an_existing_database("sale_order_sequence", "SO/%(year)s/")
        await hyphenate_shipped_document_number_prefixes(self.env)
        await hyphenate_shipped_document_number_prefixes(self.env)

        row = await self._sequence("sale_order_sequence")
        self.assertEqual(row.prefix, "SO-%(year)s-")

    def test_no_shipped_sequence_seed_uses_a_slash(self):
        """The static half: a new module must not reintroduce the convention.

        The hook repairs databases; nothing stops the next `data/` seed from shipping
        `TKT/%(year)s/` except this.
        """
        root = _repo_root()
        offenders = []
        for area in SCAN_ROOTS:
            area_dir = root / area
            if not area_dir.is_dir():
                continue
            for path in area_dir.rglob("data/*.yaml"):
                try:
                    docs = yaml.safe_load(path.read_text())
                except yaml.YAMLError:
                    continue
                for record in docs or []:
                    if not isinstance(record, dict) or record.get("data_type") != "Sequence":
                        continue
                    for part in ("prefix", "suffix"):
                        value = record.get(part) or ""
                        if "/" in value:
                            offenders.append(f"{path.relative_to(root)}: {part}={value!r}")

        self.assertFalse(
            offenders,
            "document numbers use a hyphen separator, not a slash — a slash has to be "
            "escaped or stripped in URLs, filenames, e-invoice payloads and CSV exports:\n"
            + "\n".join(offenders),
        )

    def test_the_migration_table_covers_every_shipped_sequence(self):
        """A seed added later has to be added to the table too, or its existing databases
        never move off whatever it shipped with."""
        root = _repo_root()
        seeded = {}
        for area in SCAN_ROOTS:
            area_dir = root / area
            if not area_dir.is_dir():
                continue
            for path in area_dir.rglob("data/*.yaml"):
                try:
                    docs = yaml.safe_load(path.read_text())
                except yaml.YAMLError:
                    continue
                for record in docs or []:
                    if isinstance(record, dict) and record.get("data_type") == "Sequence":
                        if record.get("identifier"):
                            seeded[record["identifier"]] = str(path.relative_to(root))

        missing = sorted(set(seeded) - set(_SHIPPED_SLASH_PREFIXES))
        self.assertFalse(
            missing,
            "these shipped sequences are not in `_SHIPPED_SLASH_PREFIXES` "
            "(fullfinity/modules/core/migrations.py), so an existing database keeps "
            "whatever they shipped with: "
            + ", ".join(f"{i} ({seeded[i]})" for i in missing),
        )
