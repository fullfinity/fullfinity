# SPDX-License-Identifier: Apache-2.0
"""The filter-path gate — a Python filter key must resolve against the schema.

The reference gate resolves every Q-expression written in YAML. One written in Python was
checked by nothing, and that boundary is where `scheduled_start__date=` shipped: `date` is
not in the ORM's lookup vocabulary, `scheduled_start` is not a relation, and the method it
sat in had no callers — so the line had never run and nothing said it could not.

These tests pin the gate's behaviour: the shipped repo is clean, it catches the real shape,
it does not accuse the legitimate ones, and it reads the lookup vocabulary from the ORM
rather than keeping a second copy that could drift.
"""

import os
import tempfile

import fullfinity
from fullfinity.engine.testing import TestCase
from fullfinity.engine import filter_path_gate as gate


def _repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _scan(model_source: str, call_source: str):
    """Run the gate over a throwaway repo root holding one model and one caller.

    A probe file inside the real tree is visible to every other gate while it exists, and
    a crashed run would leave it behind — the scanner takes its root as an argument, so
    the fixture builds a miniature tree somewhere harmless instead.
    """
    with tempfile.TemporaryDirectory() as root:
        package = os.path.join(root, "fullfinity", "modules", "probe", "models")
        os.makedirs(package)
        with open(os.path.join(package, "probe_model.py"), "w", encoding="utf-8") as handle:
            handle.write(model_source)
        with open(os.path.join(package, "probe_caller.py"), "w", encoding="utf-8") as handle:
            handle.write(call_source)
        violations, _resolved, _skipped = gate.check_filter_paths(root)
        return violations


_MODEL = (
    "class Widget(Model):\n"
    "    name = Char(max_length=64)\n"
    "    started_at = Datetime()\n"
    "    owner = ManyToOne('Party', related_name='widgets')\n"
    "\n"
    "class Party(Model):\n"
    "    name = Char(max_length=64)\n"
)


class TestFilterPathGate(TestCase):

    def test_the_repo_is_clean(self):
        violations, resolved, _skipped = gate.check_filter_paths(_repo_root())
        self.assertEqual(violations, [], f"unresolvable filter path(s): {violations}")
        # If resolution collapses, "clean" would mean "judged nothing" — so pin that the
        # gate is still actually looking at the tree.
        self.assertGreater(resolved, 500, "the gate stopped resolving call sites")

    def test_catches_a_lookup_that_does_not_exist(self):
        """The shipped bug, in miniature: `__date` is not a lookup and `started_at` is
        not a relation, so there is nothing the segment could mean."""
        found = _scan(_MODEL, "class Probe(Model):\n"
                              "    async def run(self):\n"
                              "        await Widget.filter(started_at__date=today)\n")
        self.assertEqual(len(found), 1, f"expected one violation, got {found}")
        self.assertIn("started_at", found[0])

    def test_catches_a_misspelled_field_behind_a_relation(self):
        found = _scan(_MODEL, "class Probe(Model):\n"
                              "    async def run(self):\n"
                              "        await Widget.filter(owner__nmae='x')\n")
        self.assertEqual(len(found), 1, f"expected one violation, got {found}")
        self.assertIn("nmae", found[0])

    def test_allows_a_real_lookup(self):
        self.assertEqual(
            _scan(_MODEL, "class Probe(Model):\n"
                          "    async def run(self):\n"
                          "        await Widget.filter(started_at__gte=when)\n"),
            [],
        )

    def test_allows_walking_a_relation(self):
        self.assertEqual(
            _scan(_MODEL, "class Probe(Model):\n"
                          "    async def run(self):\n"
                          "        await Widget.filter(owner__name__icontains='ac')\n"),
            [],
        )

    def test_allows_the_reverse_relation_a_related_name_creates(self):
        """`Party.widgets` exists only because Widget.owner named it — a gate that read
        the schema baseline instead of the source would report it as a typo."""
        self.assertEqual(
            _scan(_MODEL, "class Probe(Model):\n"
                          "    async def run(self):\n"
                          "        await Party.filter(widgets__name='x')\n"),
            [],
        )

    def test_allows_an_fk_id_terminal(self):
        self.assertEqual(
            _scan(_MODEL, "class Probe(Model):\n"
                          "    async def run(self):\n"
                          "        await Widget.filter(owner_id__in=ids)\n"),
            [],
        )

    def test_says_nothing_when_the_model_is_unknowable(self):
        """A queryset arriving in a variable is skipped, not guessed at — accusing on a
        guess is how a gate earns the right to be switched off."""
        self.assertEqual(
            _scan(_MODEL, "class Probe(Model):\n"
                          "    async def run(self, queryset):\n"
                          "        await queryset.filter(nonsense__nope=1)\n"),
            [],
        )

    def test_the_lookup_vocabulary_comes_from_the_orm(self):
        """One table, read by every reader. A second copy here would drift, and the gate
        would then reject a lookup the ORM accepts."""
        from fullfinity.engine.Q import _LOOKUP_MAPPINGS

        self.assertEqual(gate._lookups(), frozenset(_LOOKUP_MAPPINGS))


_SIZED = (
    "class Widget(Model):\n"
    "    kind = Selection(choices=['Small', 'Large'])\n"
)


class TestImpossibleSelectionValuesInPython(TestCase):
    """A filter naming a value its Selection can never hold — the reservation sweep's
    `move_type="Outbound"` — is reported even on a line no test runs."""

    def test_a_value_the_field_cannot_hold_is_reported(self):
        violations = _scan(_SIZED, "async def f():\n    await Widget.filter(kind='Huge').all()\n")
        self.assertEqual(len(violations), 1, violations)
        self.assertIn("Widget.kind can never be 'Huge'", violations[0])
        violations = _scan(_SIZED, "async def f():\n    await Widget.filter(kind__in=['Small', 'Hug']).all()\n")
        self.assertEqual(len(violations), 1, violations)

    def test_real_values_and_contributed_ones_pass(self):
        self.assertEqual(_scan(_SIZED, "async def f():\n    await Widget.filter(kind__in=['Small', 'Large']).all()\n"), [])
        contributed = _SIZED + "\nclass WidgetHuge(Model):\n    __inherit__ = 'Widget'\n    _selection_add = {'kind': ['Huge']}\n"
        self.assertEqual(_scan(contributed, "async def f():\n    await Widget.filter(kind='Huge').all()\n"), [],
                         "a choice another module contributes was reported")

