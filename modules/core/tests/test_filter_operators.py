# SPDX-License-Identifier: Apache-2.0
"""One filter is read by two sides, so they must cover the same operators.

A saved filter comes out of the visual filter builder as FilterGroup JSON. The BROWSER
compiles it to a Q string for the list view; PYTHON answers the same JSON in memory for
campaign segments and marketing automations (`evaluate_filter_group`). Both read the same
saved rows, so an operator one side can produce and the other cannot answer is a filter
that quietly means something different depending on who is asking.

Both directions fail silently, which is why this is a test and not a comment:

* the client's `generateQString` returns `''` for an operator missing from its map, so the
  condition is DROPPED and the list comes back unfiltered — which reads as "nothing was
  excluded", not as an error;
* the Python evaluator used to end its operator chain in `return False`, so an operator it
  had not implemented matched NO record — an audience of zero and a campaign that sends to
  nobody. It now raises instead, and this pins that nothing the picker offers can reach it.

The client's map lives in `app/src/utils/filterOperators.js` (it was four hand-kept copies,
each carrying a comment asking the next author to keep them in step) and the operators
actually offered per field type in `FIELD_TYPE_OPERATORS`. This test reads both, so it
fails if either side gains an operator the other lacks.
"""

import re
from pathlib import Path

from fullfinity.engine.base import get_model
from fullfinity.engine.filter_utils import KNOWN_OPERATORS
from fullfinity.engine.models import elevate
from fullfinity.engine.testing import TestCase

_APP = Path(__file__).resolve().parents[4] / "app" / "src" / "utils"


def _client_operator_map() -> set:
    """The operators the client knows how to compile."""
    source = (_APP / "filterOperators.js").read_text()
    body = re.search(r"export const OPERATOR_MAP = \{(.*?)\n\};", source, re.S).group(1)
    body = re.sub(r"//[^\n]*", "", body)
    return {m.group(1) for m in re.finditer(r"^\s*'?([a-zA-Z ]+?)'?\s*:", body, re.M)}


def _offered_operators() -> set:
    """The operators the filter picker actually OFFERS, across every field type."""
    source = (_APP / "filterQueryUtils.js").read_text()
    body = re.search(r"export const FIELD_TYPE_OPERATORS = \{(.*?)\n\};", source, re.S).group(1)
    body = re.sub(r"//[^\n]*", "", body)
    offered = set()
    for listing in re.findall(r"\[([^\]]*)\]", body):
        offered.update(re.findall(r"'([^']+)'", listing))
    return offered


class TestFilterOperatorsAreAnswerable(TestCase):
    async def test_the_client_map_was_readable(self):
        """A guard on this test itself: a regex that silently matches nothing proves nothing."""
        self.assertGreaterEqual(len(_client_operator_map()), 15)
        self.assertGreaterEqual(len(_offered_operators()), 8)

    async def test_python_answers_every_operator_the_picker_offers(self):
        # The live direction. An operator a user can pick, that Python cannot evaluate,
        # is a campaign segment that silently matches nobody.
        missing = sorted(_offered_operators() - KNOWN_OPERATORS)
        self.assertEqual(
            missing, [],
            f"the filter picker offers {missing}, which evaluate_filter_group cannot answer",
        )

    async def test_python_answers_everything_the_client_can_compile(self):
        # The latent direction: adding an operator to FIELD_TYPE_OPERATORS is a one-line
        # change, and the client already maps more than it offers. This keeps that one line
        # from being the whole bug.
        missing = sorted(_client_operator_map() - KNOWN_OPERATORS)
        self.assertEqual(
            missing, [],
            f"the client can compile {missing}, which evaluate_filter_group cannot answer",
        )

    async def test_python_invents_no_operator_the_client_cannot_produce(self):
        extra = sorted(KNOWN_OPERATORS - _client_operator_map())
        self.assertEqual(
            extra, [],
            f"evaluate_filter_group answers {extra}, which no client surface can produce",
        )

    async def test_an_unanswerable_operator_raises_rather_than_matching_nothing(self):
        from fullfinity.engine.exceptions import ValidationError
        from fullfinity.engine.filter_utils import evaluate_condition

        with elevate():
            Contact = get_model("Contact")
            record = (await Contact.create(name="zz_filter_probe"))[0]
        with self.assertRaises(ValidationError):
            await evaluate_condition(
                {"type": "condition", "field": "name",
                 "operator": "sounds a bit like", "value": "x"},
                record,
            )


class TestEveryGateScansTheSameRoots(TestCase):
    """A gate with a blind spot reports OK — not "OK, having read nothing".

    Each static gate used to carry its own copy of "where does first-party code live",
    spelled four different ways. They drifted, invisibly:

    * the view, manifest and Selection-label gates never looked at `custom/` at all;
    * the follow-field gate scanned `fullfinity/custom` — a path that does not exist.

    That is 19 shipped modules (the platform, billing and identity suite) whose views were
    never composition-checked, whose manifests were never validated, and whose Selection
    choices were never checked to read as labels. Every one of those gates was green
    throughout, because green meant something different in each of them.

    `engine/gate_scope.py` is now the one answer. This pins that no gate has quietly gone
    back to keeping its own.
    """

    async def test_no_gate_declares_its_own_module_roots(self):
        import re
        from pathlib import Path

        engine = Path(__file__).resolve().parents[3] / "engine"
        # Two declarations are a DIFFERENT concept and must keep their own:
        #
        #   schema_baseline.PRODUCT_ROOTS — "first-party product" versus custom/third-party.
        #     `is_under_product()` keys the migration ledger and the upgrade report on it, and
        #     it excludes `custom/` ON PURPOSE. Folding it into MODULE_ROOTS would make every
        #     internal module subject to the append-only schema gate.
        #   controller_inherit_gate._SCAN_ROOTS — the whole `fullfinity` package plus `custom`,
        #     walked for controller CLASS BODIES rather than for installable modules.
        #
        # Named rather than pattern-excluded, so removing one is a deliberate edit here.
        SEPARATE_CONCEPTS = {"schema_baseline.py", "controller_inherit_gate.py"}
        # A literal path to a module root, assigned to a roots-shaped name. Importing the
        # shared constant under a local alias is the supported form and does not match.
        offender = re.compile(
            r"^_?[A-Z_]*ROOTS[A-Z_]*\s*=\s*[\[(].*?(modules|enterprise|custom)", re.M | re.S
        )
        bad = []
        for path in sorted(engine.glob("*.py")):
            if path.name == "gate_scope.py" or path.name in SEPARATE_CONCEPTS:
                continue
            head = path.read_text()[:8000]
            for match in offender.finditer(head):
                snippet = match.group(0).split("\n")[0][:70]
                bad.append(f"{path.name}: {snippet}")
        self.assertEqual(
            bad, [],
            "these declare their own module roots instead of importing gate_scope — the "
            "drift that left `custom/` unscanned by three gates:\n  " + "\n  ".join(bad),
        )

    async def test_custom_is_a_module_root_and_holds_real_modules(self):
        # The root that kept being left out. If this ever goes to zero the constant should
        # be revisited deliberately, not silently carried.
        from fullfinity.engine.gate_scope import MODULE_ROOTS, module_dirs

        self.assertIn("custom", MODULE_ROOTS)
        repo = Path(__file__).resolve().parents[4]
        found = [p for p in module_dirs(str(repo)) if "/custom/" in p or p.startswith("custom/")]
        self.assertGreater(len(found), 0, "custom/ holds no modules — is it still a root?")

    async def test_every_declared_root_exists(self):
        # `fullfinity/custom` looked right and was scanned for years; it has never existed.
        from fullfinity.engine.gate_scope import ALL_FIRST_PARTY_ROOTS

        repo = Path(__file__).resolve().parents[4]
        missing = [r for r in ALL_FIRST_PARTY_ROOTS if not (repo / r).is_dir()]
        self.assertEqual(missing, [], f"declared but absent: {missing}")
