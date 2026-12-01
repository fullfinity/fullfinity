# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Every `visible:` rule in this module's views compares against a VALUE.

`Q(state=Sent)` parses — `Sent` is read as a name nobody supplied — and evaluates to
False for every record, so the Award and Start Tender buttons it guarded never appeared,
with nothing raised anywhere. The value must be quoted: `Q(state='Sent')`.
"""

from pathlib import Path

import yaml

from fullfinity.engine.testing import TestCase
from fullfinity.engine.q_expression_utils import UNBOUND, parse_q_expression

_VIEWS = Path(__file__).resolve().parent.parent / "views"


def _visible_rules(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "visible" and isinstance(value, str) and value.startswith("Q("):
                yield value
            else:
                yield from _visible_rules(value)
    elif isinstance(node, list):
        for item in node:
            yield from _visible_rules(item)


def _unbound_conditions(parsed):
    if parsed.get("type") == "condition":
        return [parsed["field"]] if parsed.get("value") is UNBOUND else []
    found = []
    for child in parsed.get("children", []) or []:
        found.extend(_unbound_conditions(child))
    return found


class TestViewVisibilityRules(TestCase):
    async def test_visible_rules_compare_against_quoted_values(self):
        offenders = []
        for path in sorted(_VIEWS.glob("*.yaml")):
            for rule in _visible_rules(yaml.safe_load(path.read_text())):
                if _unbound_conditions(parse_q_expression(rule)):
                    offenders.append(f"{path.name}: {rule}")
        self.assertEqual(offenders, [], "unquoted value in a visible rule")
