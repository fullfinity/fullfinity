# SPDX-License-Identifier: Apache-2.0
"""One list of offered custom-field types — `modules/core/custom_field_types.py`.

Builder's editor receives it in the generated shared vocabulary; the Developer screen's type
picker writes it out as `choices`, which this pins to the list (value, label and order), so
the two places that define a field cannot offer different things.
"""
import os

import yaml

from fullfinity.engine import default_widgets
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.custom_field_types import OFFERED_FIELD_TYPES, OFFERED_TYPE_NAMES

_VIEWS = os.path.join(os.path.dirname(__file__), "..", "views", "developer_views.yaml")


def _type_picker_choices():
    for record in yaml.safe_load(open(_VIEWS)):
        if record.get("identifier") != "dev_custom_field_form_view":
            continue
        stack = list(record["arch"])
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if node.get("type") == "field" and node.get("name") == "field_type":
                    return node["properties"]["choices"]
                stack.extend(v for v in node.values() if isinstance(v, (list, dict)))
            elif isinstance(node, list):
                stack.extend(node)
    raise AssertionError("dev_custom_field_form_view has no field_type picker")


class CustomFieldTypesOfferedTest(TestCase):
    async def test_developer_screen_offers_exactly_the_list(self):
        offered = [(value, label) for value, label, _icon in OFFERED_FIELD_TYPES]
        choices = [(c["value"], c["label"]) for c in _type_picker_choices()]
        self.assertEqual(choices, offered)

    async def test_every_offered_type_can_be_stored_and_drawn(self):
        stored = set(get_model("CustomField").field_type.choices)
        for name in OFFERED_TYPE_NAMES:
            self.assertIn(name, stored, f"{name} is offered but CustomField cannot store it")
            self.assertIn(
                name, default_widgets.FORM,
                f"{name} is offered but has no form widget, so it would draw nothing",
            )

    async def test_binary_is_not_offered(self):
        self.assertNotIn("Binary", OFFERED_TYPE_NAMES)
