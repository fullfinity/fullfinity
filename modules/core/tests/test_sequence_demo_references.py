# SPDX-License-Identifier: Apache-2.0
"""Guard: demo data must not hard-code a name a COUNTER will hand out again.

`Sequence.get_next` reads a stored counter and writes it back incremented, and a model
fills the field from it only when the caller left it empty. So a seeded record that spells
the value out keeps the counter where it is while occupying the string the counter is about
to produce: the install survives (the seed writes the literal straight in) and the FIRST
record created afterwards collides. That is how the suite once collected 162
`duplicate key … Key (code)=(SUB00001)` errors.

**Document numbers no longer work this way and are not the subject here.** An invoice, an
order, a payment take their number from `_numbering`, which derives it from the documents
that already exist — a record arriving with its own number simply moves the series on, so
seeding one is harmless (pinned by `orm_selftest`'s
`test_a_supplied_number_is_kept_and_moves_the_series_on`). What remains counter-backed is
GENERATED NAMES — lot codes, serial numbers — where a gap means nothing and there is no
scope to derive within. Those still carry the hazard, and this is their guard.

Complements `test_sequence_seed_integrity`, which covers the two ways the *sequence seed*
itself is wrong (a reset with no period token in the pattern; a seed missing `apply_once`).
This one covers the *seeded records* on the other side of the same collision.
"""

import ast
import pathlib
import re

import yaml

from fullfinity.engine.testing import TestCase

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")


def _repo_root():
    return pathlib.Path(__file__).resolve().parents[3].parent


def _sequence_backed_fields(root):
    """Every (model, field) a model fills from `Sequence.get_next(...)` in its own code.

    Read from the source rather than a hand-kept list, so a model that starts using a
    sequence is covered the day it does. Keyed on the assignment target, which is how these
    are written throughout: `record["name"] = await Sequence.get_next("…")`.
    """
    found = set()
    for area in SCAN_ROOTS:
        area_dir = root / area
        if not area_dir.is_dir():
            continue
        for py in area_dir.rglob("*.py"):
            if "/tests/" in str(py):
                continue
            try:
                tree = ast.parse(py.read_text())
            except (SyntaxError, UnicodeDecodeError):
                continue
            for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
                for node in ast.walk(cls):
                    if not isinstance(node, ast.Assign):
                        continue
                    call = node.value
                    if isinstance(call, ast.Await):
                        call = call.value
                    if not isinstance(call, ast.Call):
                        continue
                    func = call.func
                    if not (isinstance(func, ast.Attribute) and func.attr == "get_next"):
                        continue
                    for target in node.targets:
                        # `record["name"] = …` / `vals["code"] = …`
                        if (
                            isinstance(target, ast.Subscript)
                            and isinstance(target.slice, ast.Constant)
                            and isinstance(target.slice.value, str)
                        ):
                            found.add((cls.name, target.slice.value))
    return found


def _seeded_records(root):
    for area in SCAN_ROOTS:
        area_dir = root / area
        if not area_dir.is_dir():
            continue
        for path in sorted(area_dir.rglob("*.yaml")):
            if "demo" not in path.parts and "data" not in path.parts:
                continue
            try:
                records = yaml.safe_load(path.read_text())
            except yaml.YAMLError:
                continue
            if not isinstance(records, list):
                continue
            for record in records:
                if isinstance(record, dict) and record.get("data_type"):
                    yield path, record


class TestSequenceDemoReferences(TestCase):
    async def test_demo_leaves_sequence_backed_references_to_the_sequence(self):
        root = _repo_root()
        # The model class that OWNS the create() override is not always the model named in the
        # YAML — an `__inherit__` extension carries a different class name — so match on the
        # field name against the set of models that fill it, by suffix as well as exactly.
        backed = _sequence_backed_fields(root)
        by_field = {}
        for model, field in backed:
            by_field.setdefault(field, set()).add(model)

        offenders = []
        for path, record in _seeded_records(root):
            data_type = record["data_type"]
            for field, owners in by_field.items():
                if field not in record:
                    continue
                matched = sorted(o for o in owners if o == data_type or o.startswith(data_type))
                if not matched:
                    continue
                offenders.append(
                    f"{path.relative_to(root)}:{record.get('identifier')} sets "
                    f"{data_type}.{field}={record[field]!r}, which {'/'.join(matched)} fills "
                    f"from a Sequence — the counter stays put and the next record created "
                    f"collides on it."
                )

        self.assertEqual(
            offenders,
            [],
            "Demo/data records must leave a sequence-backed reference unset and let the "
            "sequence issue it, exactly as the sale and purchase order demos do:\n  "
            + "\n  ".join(offenders),
        )

    async def test_the_scan_actually_finds_the_known_counter_backed_fields(self):
        """A guard whose scan silently matches nothing would pass forever.

        Pins the detection itself, on a model written the way these assignments are written,
        rather than on whichever real model happens to draw from a counter today: the last two
        (the Produce panel's lot number and serial prefix) now draw only when production is
        recorded, so the real tree may legitimately hold none.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            module = root / SCAN_ROOTS[0] / "sample" / "models"
            module.mkdir(parents=True)
            (module / "sample.py").write_text(
                "class Ticket(Model):\n"
                "    async def create(cls, records):\n"
                "        for record in records:\n"
                "            record[\"reference\"] = await Sequence.get_next(\"ticket\")\n"
            )
            self.assertEqual(_sequence_backed_fields(root), {("Ticket", "reference")})
