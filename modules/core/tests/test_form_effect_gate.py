# SPDX-License-Identifier: Apache-2.0
"""The form-effect gate — a form effect may not be the only thing that sets a stored field.

An effect runs only when a person changes a field on a form; a record created through the API,
an import or an assistant never gets what it sets. Found as a purchase line created through MCP
at a price of 0 — carried through its receipt and bill at 0 — because only the product effect
priced a line. These tests pin the gate: the shipped tree is clean, it flags the real shape, it
leaves alone what an effect is still right for, and the ratchet only shrinks.
"""

import os
import tempfile

import fullfinity
from fullfinity.engine import form_effect_gate as gate
from fullfinity.engine.testing import TestCase


def _repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


_REGISTRY = {
    "Probe": {
        "fields": {
            "price": {"type": "Monetary", "store": True},
            "total": {"type": "Monetary", "store": True, "calculate": "compute_total"},
            "currency": {"type": "ManyToOne", "store": True, "related_field": "order__currency"},
            "label": {"type": "Char", "store": False, "calculate": "compute_label"},
            "lines": {"type": "OneToMany", "store": True},
        }
    },
    "ProbeWizard": {"_transient": True, "fields": {"price": {"type": "Monetary", "store": True}}},
}


def _scan(body: str, model: str = "Probe"):
    """The gate over one throwaway model file, in a throwaway repo root."""
    source = f"class {model}(Model):\n" + body
    with tempfile.TemporaryDirectory() as root:
        package = os.path.join(root, "fullfinity", "modules", "probe", "models")
        os.makedirs(package)
        with open(os.path.join(package, "probe.py"), "w", encoding="utf-8") as handle:
            handle.write(source)
        return gate.check_form_effects(root, _REGISTRY)


class TestFormEffectGate(TestCase):
    async def test_repo_is_clean(self):
        from fullfinity.engine.schema_baseline import build_model_registry, gate_module_universe

        modules, _dirs = gate_module_universe()
        registry = await build_model_registry(module_list=modules)
        self.assertEqual(gate.check_form_effects(_repo_root(), registry), [])

    async def test_flags_a_stored_field_only_an_effect_sets(self):
        found = _scan(
            "    @Model.ui_effect('product')\n"
            "    async def on_product_change(self):\n"
            "        self.price = 10.0\n"
        )
        self.assertEqual(len(found), 1, found)
        self.assertIn("Probe.price", found[0])
        self.assertIn("editable compute", found[0])

    async def test_leaves_alone_what_an_effect_is_still_right_for(self):
        found = _scan(
            "    @Model.ui_effect('product')\n"
            "    async def on_product_change(self):\n"
            "        self.total = 1.0\n"         # already a compute
            "        self.currency = None\n"     # a mirror
            "        self.label = 'x'\n"         # not stored
            "        self.lines = []\n"          # owned rows
            "        self.price = None\n"       # clearing a choice, not deriving one
            "        for line in self.lines:\n"
            "            line.price = 2.0\n"     # another record
        )
        self.assertEqual(found, [])

    async def test_a_transient_model_is_screen_state(self):
        found = _scan(
            "    @Model.ui_effect('product')\n"
            "    async def on_product_change(self):\n"
            "        self.price = 10.0\n",
            model="ProbeWizard",
        )
        self.assertEqual(found, [])

    async def test_a_plain_method_is_not_an_effect(self):
        found = _scan("    async def reprice(self):\n        self.price = 10.0\n")
        self.assertEqual(found, [])

    async def test_allowlist_only_shrinks(self):
        # Moving a field onto an editable compute deletes its line; nothing may be added. If
        # this number grew, a new form-only value was allowlisted instead of moved.
        self.assertLessEqual(
            len(gate._ALLOWED), 0,
            "the form-effect allowlist grew — make the field an editable compute instead",
        )

    async def test_deliberate_set_stays_small_and_separate(self):
        self.assertEqual(gate._ALLOWED & gate._DELIBERATE, frozenset())
        self.assertLessEqual(
            len(gate._DELIBERATE), 9,
            "an effect was declared permanent screen behaviour — justify it beside its entry",
        )

    async def test_allowlist_entries_are_real(self):
        """A stale entry silently weakens the gate, so every listed site must still exist."""
        from fullfinity.engine.schema_baseline import build_model_registry, gate_module_universe

        modules, _dirs = gate_module_universe()
        registry = await build_model_registry(module_list=modules)
        found = {
            (rel, method, field)
            for rel, _line, _model, method, field in gate.iter_form_only_fields(_repo_root(), registry)
        }
        stale = (gate._ALLOWED | gate._DELIBERATE) - found
        self.assertEqual(stale, set(), "fixed sites still listed — delete their lines")
