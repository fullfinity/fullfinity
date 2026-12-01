# SPDX-License-Identifier: Apache-2.0
"""The calculated-field gate — a computed field may not query once per record.

A calculated field's method is handed the whole page (`self` is the recordset), so a query inside
`for record in self:` costs one round trip per ROW. Most of these fields are non-stored, so a
list view pays it on every render. The gate keeps new ones out; these tests pin its behaviour:
the shipped repo is clean, the scanner flags the real shape, it does NOT flag the batched
idioms, and the allowlist can only shrink.
"""

import ast
import os
import tempfile

import fullfinity
from fullfinity.engine.testing import TestCase
from fullfinity.engine import calculated_query_gate as gate


def _repo_root():
    # .../fullfinity/__init__.py -> .../fullfinity -> repo root
    return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _scan_source(source: str):
    """Run the gate over one throwaway module in a throwaway REPO ROOT.

    Deliberately not a temp dir inside the real `fullfinity/modules/` — a probe file there is
    visible to every other gate while it exists (the license gate reported it), and a crashed
    run would leave it behind. The scanner takes the root as an argument, so the fixture can
    build a whole miniature tree somewhere harmless instead.
    """
    with tempfile.TemporaryDirectory() as root:
        package = os.path.join(root, "fullfinity", "modules", "probe", "models")
        os.makedirs(package)
        with open(os.path.join(package, "probe.py"), "w", encoding="utf-8") as handle:
            handle.write(source)
        return gate.check_calculated_queries(root)


class TestCalculatedQueryGate(TestCase):
    def test_repo_is_clean(self):
        # Every calculated field either batches, declares an aggregate, or is on the ratchet — so the
        # gate finds nothing. A regression means a new per-record query was introduced.
        self.assertEqual(gate.check_calculated_queries(_repo_root()), [])

    def test_flags_a_query_inside_a_self_loop(self):
        found = _scan_source(
            "class Probe:\n"
            "    @Model.calculate()\n"
            "    async def compute_thing(self):\n"
            "        for record in self:\n"
            "            record.n = await Thing.filter(parent=record).count()\n"
        )
        self.assertEqual(len(found), 1, f"expected one violation, got {found}")
        self.assertIn("compute_thing", found[0])

    def test_does_not_flag_fetch_related(self):
        # `Cursor.fetch_related` delegates to the SET, so this is already one query per level
        # for the whole page — it is the documented idiom, not a violation.
        self.assertEqual(
            _scan_source(
                "class Probe:\n"
                "    @Model.calculate()\n"
                "    async def compute_thing(self):\n"
                "        for record in self:\n"
                "            await record.fetch_related('lines')\n"
                "            record.n = len(record.lines or [])\n"
            ),
            [],
        )

    def test_does_not_flag_a_query_outside_the_loop(self):
        # One grouped query for the page, then distribute — the shape the gate is steering to.
        self.assertEqual(
            _scan_source(
                "class Probe:\n"
                "    @Model.calculate()\n"
                "    async def compute_thing(self):\n"
                "        ids = [r.id for r in self]\n"
                "        rows = await Thing.filter(parent__in=ids).group_by('parent__id').all()\n"
                "        for record in self:\n"
                "            record.n = rows.get(record.id, 0)\n"
            ),
            [],
        )

    def test_does_not_flag_a_plain_method(self):
        # Only calculated fields are scanned: an action method holds ONE record, so a query there is
        # a query for one record, which is exactly right.
        self.assertEqual(
            _scan_source(
                "class Probe:\n"
                "    async def action_do(self):\n"
                "        for record in self:\n"
                "            record.n = await Thing.filter(parent=record).count()\n"
            ),
            [],
        )

    def test_allowlist_only_shrinks(self):
        # The ratchet: sites that predate the gate and should still be fixed. Fixing one
        # deletes its line; nothing may be added. If this number grew, a new per-record query
        # was allowlisted instead of fixed.
        self.assertLessEqual(
            len(gate._ALLOWED),
            15,
            "the calculated-field allowlist grew — fix the calculated field instead of allowlisting it",
        )

    def test_deliberate_set_stays_small_and_separate(self):
        # `_DELIBERATE` is where a per-record query is the RIGHT answer, so it is not a
        # backlog and must not become a parking space for unfinished work. Nothing may be in
        # both sets, and growing it is a design decision that should fail here first.
        self.assertEqual(gate._ALLOWED & gate._DELIBERATE, frozenset())
        self.assertLessEqual(
            len(gate._DELIBERATE),
            3,
            "a case was declared permanent — justify it in the comment beside its entry",
        )

    def test_allowlist_entries_are_real(self):
        # A stale entry (file renamed, compute fixed or deleted) silently weakens the gate,
        # so every allowlisted path must still exist.
        root = _repo_root()
        for rel_path, _function in gate._ALLOWED:
            self.assertTrue(
                os.path.exists(os.path.join(root, rel_path)),
                f"allowlisted path no longer exists: {rel_path}",
            )
