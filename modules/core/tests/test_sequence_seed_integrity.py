# SPDX-License-Identifier: Apache-2.0
"""Guard: a seeded Sequence must not be able to hand out the same reference twice.

Two ways a seed gets that wrong, both silent until a unique reference column rejects a row
(or worse, a non-unique one accepts it):

R1 — a reset frequency with no matching date token in the pattern. A reset keeps a separate
counter per period, so the first document of every period formats identically: `CON-` with a
Yearly reset renders CON-00001 in 2018 and again in 2019. This shipped — hr_contract's demo
contracts span 2018-2026, so the module's own install died on a duplicate contract_ref.

R2 — a sequence seeded without `apply_once`. A seed without it is re-applied on every module
update, overwriting the existing row field by field. That silently reverts the customer's
numbering scheme — their prefix, size and reset frequency — and on a non-resetting sequence
it also rewinds `next_number` to 1, re-issuing lot, serial and employee references that
already exist.

So a Sequence seed creates the record and never touches it again: the numbering scheme
belongs to whoever runs the system. A correction to what we shipped (R1's, for instance)
travels by ledger hook, which can be narrow enough to leave an adopted scheme alone — see
`hr_contract/migrations.py`.

Source-scanned rather than registry-scanned so it covers every module on disk, not just the
ones installed in this run.
"""

import pathlib
import re

import yaml

from fullfinity.engine.testing import TestCase

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

# Tokens that make a rendered number unique per reset period. Any one of them is enough.
# `year` and `y` are interchangeable (4- vs 2-digit); a finer reset needs its own token
# *plus* the year, since month "03" repeats every year.
REQUIRED_TOKENS = {
    "Yearly": ({"year", "y"},),
    "Monthly": ({"year", "y"}, {"month"}),
    "Weekly": ({"year", "y"}, {"woy"}),
    "Daily": ({"year", "y"}, {"doy"}, {"month", "day"}),
}

TOKEN_RE = re.compile(r"%\((\w+)\)s")


def _seeded_sequences():
    """Every `data_type: Sequence` record in a module's data/ or demo/ YAML."""
    for root in SCAN_ROOTS:
        root_path = pathlib.Path(root)
        if not root_path.is_dir():
            continue
        for path in sorted(root_path.rglob("*.yaml")):
            parts = path.parts
            if "data" not in parts and "demo" not in parts:
                continue
            try:
                records = yaml.safe_load(path.read_text())
            except yaml.YAMLError:
                continue
            if not isinstance(records, list):
                continue
            for record in records:
                if isinstance(record, dict) and record.get("data_type") == "Sequence":
                    yield path, record


class TestSequenceSeedIntegrity(TestCase):
    async def test_resetting_sequence_carries_its_period_in_the_pattern(self):
        offenders = []
        for path, record in _seeded_sequences():
            frequency = record.get("reset_frequency") or "Never"
            if frequency == "Never":
                continue
            pattern = f"{record.get('prefix') or ''}{record.get('suffix') or ''}"
            tokens = set(TOKEN_RE.findall(pattern))
            missing = [
                group for group in REQUIRED_TOKENS.get(frequency, ()) if not (tokens & group)
            ]
            if missing:
                wanted = " and ".join("/".join(sorted(group)) for group in missing)
                offenders.append(
                    f"{path}:{record.get('identifier')} resets {frequency} but its pattern "
                    f"{pattern!r} has no %({wanted})s — every period restarts at the same string."
                )

        self.assertEqual(
            offenders,
            [],
            "A resetting sequence must put its period in the prefix/suffix, or it re-issues "
            "the same reference each period:\n  " + "\n  ".join(offenders),
        )

    async def test_sequence_is_seeded_apply_once(self):
        offenders = []
        for path, record in _seeded_sequences():
            if record.get("apply_once"):
                continue
            frequency = record.get("reset_frequency") or "Never"
            damage = (
                f"rewinding next_number to {record.get('next_number', 1)}"
                if frequency == "Never"
                else "reverting the prefix and reset frequency"
            )
            offenders.append(
                f"{path}:{record.get('identifier')} is re-applied on every module update, "
                f"{damage} over whatever the customer set."
            )

        self.assertEqual(
            offenders,
            [],
            "A Sequence seed must be apply_once — the numbering scheme belongs to whoever runs "
            "the system, and corrections travel by ledger hook instead:\n  " + "\n  ".join(offenders),
        )
