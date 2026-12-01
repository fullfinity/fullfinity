# SPDX-License-Identifier: Apache-2.0
"""Guard: company relation widgets are auto-gated to `core_multi_company`.

On a single-company install the company selector is noise, so during view composition
any widget bound to a relation to the `Company` model gets `core_multi_company` added to
its `groups` (client-side widget filter then hides the input from users outside the group).
This is widget-level only — the value still serializes — so it must NOT be confused with
field-level `groups` (which omits the value).

These tests pin the helper's behavior AND enforce that views never hand-declare the gate
again (it's redundant and drifts — that's the bug this whole mechanism removed).
"""

import glob
import yaml
import re

from fullfinity.engine.testing import TestCase
from fullfinity.engine.action_builder import (
    _maybe_gate_company_widget,
    _MULTI_COMPANY_GROUP,
    process_views,
)


class TestCompanyWidgetAutoGate(TestCase):
    async def test_company_relation_gets_gated(self):
        data = {"name": "company", "properties": {"widget": "DataCombo"}}
        _maybe_gate_company_widget(data, {"related_model": "Company", "type": "ManyToOne"})
        self.assertIn(_MULTI_COMPANY_GROUP, data["properties"]["groups"])

    async def test_many_to_many_company_relation_gets_gated(self):
        # `companies` (M2M to Company) must be gated too.
        data = {"name": "companies"}
        _maybe_gate_company_widget(data, {"related_model": "Company", "type": "ManyToMany"})
        self.assertEqual(data["properties"]["groups"], [_MULTI_COMPANY_GROUP])

    async def test_non_company_relation_untouched(self):
        data = {"name": "contact", "properties": {"widget": "DataCombo"}}
        _maybe_gate_company_widget(data, {"related_model": "Contact", "type": "ManyToOne"})
        self.assertNotIn("groups", data["properties"])

    async def test_explicit_opt_out_respected(self):
        data = {"name": "company", "properties": {"company_gate": False}}
        _maybe_gate_company_widget(data, {"related_model": "Company", "type": "ManyToOne"})
        self.assertNotIn("groups", data["properties"])

    async def test_no_duplicate_when_already_present(self):
        data = {"name": "company", "properties": {"groups": [_MULTI_COMPANY_GROUP]}}
        _maybe_gate_company_widget(data, {"related_model": "Company", "type": "ManyToOne"})
        self.assertEqual(data["properties"]["groups"], [_MULTI_COMPANY_GROUP])

    async def test_missing_field_info_is_a_noop(self):
        data = {"name": "company"}
        _maybe_gate_company_widget(data, None)
        self.assertNotIn("properties", data)


class TestCompanyGateEndToEnd(TestCase):
    """Prove the auto-gate fires through real view composition, not just the helper —
    i.e. `field_info` actually carries `related_model` at the composition call sites.
    Uses `Contact` (a core model with a `company` relation)."""

    async def test_composition_gates_company_field(self):
        view = {"type": "field", "name": "company", "properties": {"widget": "DataCombo"}}
        await process_views(view, view_model="Contact", view_type="Form")
        self.assertIn(_MULTI_COMPANY_GROUP, view["properties"].get("groups", []))

    async def test_composition_leaves_non_company_field(self):
        view = {"type": "field", "name": "name", "properties": {}}
        await process_views(view, view_model="Contact", view_type="Form")
        self.assertNotIn("groups", view.get("properties", {}))



def _declares_group(node, group):
    """True if `group` appears in any `groups:` list anywhere in the parsed structure.

    Walks every mapping/sequence rather than a fixed path, since `groups:` is authored on
    menus, actions and individual view nodes alike.
    """
    if isinstance(node, dict):
        declared = node.get("groups")
        if isinstance(declared, (list, tuple)):
            for entry in declared:
                # Plain name, or the ["link", [...]] / ["link", "name"] command form.
                if entry == group:
                    return True
                if isinstance(entry, (list, tuple)) and group in _flatten(entry):
                    return True
        return any(_declares_group(value, group) for value in node.values())
    if isinstance(node, (list, tuple)):
        return any(_declares_group(item, group) for item in node)
    return False


def _flatten(value):
    """Every scalar inside an arbitrarily nested list/tuple."""
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _flatten(item)
    else:
        yield value


class TestNoManualCompanyGateInViews(TestCase):
    """Company fields are auto-gated, so no view YAML should hand-declare the group on one.
    A reappearance means someone re-introduced the redundant, drift-prone pattern."""

    async def test_no_view_hand_declares_multi_company_group(self):
        """Scans parsed `groups:` declarations, not raw file text.

        A substring search over the file also matches the group named in a COMMENT — and a
        comment explaining why a company field needs no gate is exactly what someone writes
        after learning the rule. Failing the build for documenting the behaviour taught the
        opposite lesson: delete the explanation to make the guard happy.
        """
        offenders = []
        for path in glob.glob("fullfinity/**/views/*.yaml", recursive=True):
            with open(path) as handle:
                try:
                    documents = yaml.safe_load(handle) or []
                except yaml.YAMLError:
                    continue  # the view gate reports malformed YAML; not this test's job
            if _declares_group(documents, _MULTI_COMPANY_GROUP):
                offenders.append(path)
        self.assertEqual(
            offenders,
            [],
            f"These view files hand-declare `{_MULTI_COMPANY_GROUP}` — company relations are "
            f"auto-gated during composition, so drop it (opt out with `company_gate: false` "
            f"if a widget genuinely must always show): {offenders}",
        )
