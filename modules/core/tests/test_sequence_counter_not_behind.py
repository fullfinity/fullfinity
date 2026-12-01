# SPDX-License-Identifier: Apache-2.0
"""Guard: an installed database's sequence counters must be ahead of the rows they numbered.

`Sequence.get_next` hands out `next_number` and buffers the increment through the ORM's
deferred-write cache, which materializes on the next read of that model or at commit. So a
counter that is issuing correctly can still be left one behind in the database if the last
write of an install is never flushed — the rows are there, the counter is not, and the next
record anyone creates is handed a reference that already exists.

That shipped as 12 demo orders numbered SO-2026-00001-00012 with the counter still at 12:
160 of the 232 sales tests errored on `saleorder_name_key`, and purchase the same way on
`purchaseorder_name_key`. The install path drove its writes on a raw connection rather than
through `get_connection()`, so nothing ever reached the commit-time flush, and the per-test
teardown then cleared the buffer along with the writes the savepoint had genuinely undone.

The check is the symptom itself: ask each sequence for the value it would issue next and
assert no record is already sitting on it. It reads rather than writes — the increment this
takes is undone with the rest of the test.

Complements the other two sides of the same collision:
  * `test_sequence_demo_references` — demo data hard-coding a reference the sequence will reissue.
  * `test_sequence_seed_integrity`  — a malformed sequence seed (reset with no period token, or
    a seed missing `apply_once`).

Scope: a document numbered through `_numbering` (orders, invoices, transfers) has no counter
to fall behind — its next number is derived from the highest one already written. Only a
series drawn with `Sequence.get_next` still keeps a stored counter, and those numbers usually
pass through a wizard field before landing on a record, so the record they number cannot be
read off the call. `COUNTER_SERIES` names it, and every `get_next("<series>")` in the tree must
appear there: a new counter-driven series fails here until it is mapped (or moved onto
`_numbering`), instead of passing while checking nothing — which is what this test did once
numbering moved, because it looked only for `record["x"] = await Sequence.get_next(...)`.
"""

import ast
import pathlib

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

# series identifier -> (model, field) whose stored values the series must stay ahead of.
COUNTER_SERIES = {
    "lot_number_sequence": ("Lot", "name"),
    "serial_number_sequence": ("Lot", "name"),
}


def _repo_root():
    return pathlib.Path(__file__).resolve().parents[3].parent


def _counter_series_drawn(root):
    """{identifier: [where]} for every `<x>.get_next("<literal>")` outside tests."""
    found = {}
    for area in SCAN_ROOTS:
        area_dir = root / area
        if not area_dir.is_dir():
            continue
        for py in area_dir.rglob("*.py"):
            if "/tests/" in str(py) or py.name == "sequence.py":
                continue
            try:
                tree = ast.parse(py.read_text())
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get_next"
                ):
                    continue
                arg = node.args[0] if node.args else next(
                    (kw.value for kw in node.keywords if kw.arg == "identifier"), None
                )
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    found.setdefault(arg.value, []).append(f"{py.relative_to(root)}:{node.lineno}")
    return found


class SequenceCounterNotBehindTest(TestCase):
    async def test_every_counter_series_names_what_it_numbers(self):
        drawn = _counter_series_drawn(_repo_root())
        self.assertTrue(drawn, "no `get_next` call found — the scan is broken")
        unmapped = {k: v for k, v in drawn.items() if k not in COUNTER_SERIES}
        self.assertEqual(
            {}, unmapped,
            "A series drawn from a stored counter is not in COUNTER_SERIES, so nothing checks "
            "that its counter stays ahead of the records it numbers. Map it, or number the "
            "field through `_numbering` instead.",
        )

    async def test_next_value_is_not_already_taken(self):
        Sequence = get_model("Sequence")
        registry = env_ctx.get().model_registry
        checked = []
        collisions = []
        for identifier, (model_name, field_name) in sorted(COUNTER_SERIES.items()):
            # The seeded Sequence row and the model are the installed-signal; a scoped run
            # may install neither.
            if model_name not in registry or not await Sequence.filter(identifier=identifier).first():
                continue
            next_value = await Sequence.get_next(identifier)
            existing = await get_model(model_name).filter(**{field_name: next_value}).first()
            checked.append(identifier)
            if existing:
                collisions.append(
                    f"{model_name}.{field_name}: sequence '{identifier}' would issue "
                    f"{next_value!r}, which record id={existing.id} already holds"
                )

        if not checked:
            self.skipTest("no counter-driven series installed — nothing to verify")
        self.assertEqual(
            [],
            collisions,
            "Sequence counters are behind the records they numbered:\n  " + "\n  ".join(collisions),
        )
