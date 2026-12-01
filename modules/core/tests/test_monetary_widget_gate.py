# SPDX-License-Identifier: Apache-2.0
"""`widget: Monetary` is bound to a `Monetary` field — the widget cannot add a currency.

The widget draws its currency from the field's declared `currency_field`. On a `Float` it has
none to draw, so it shows the bare number exactly as a NumberInput would, and nothing raises.
That is how commissions, a customer's total due and shipping prices showed "498.00" in a
multi-currency company. `check --only views` reports the pairing.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import check_monetary_widget_fields

FIELDS = {
    "total": {"type": "Monetary", "currency_field": "currency"},
    "rate": {"type": "Float"},
    "currency": {"type": "ManyToOne"},
}


def _field(name, **props):
    node = {"type": "field", "name": name}
    if props:
        node["properties"] = props
    return node


class MonetaryWidgetGateTest(TestCase):
    async def test_a_float_drawn_as_money_is_reported(self):
        arch = [{"type": "row", "content": [{"type": "column", "span": 6, "content": [
            _field("rate", widget="Monetary"),
        ]}]}]
        found = check_monetary_widget_fields(arch, FIELDS)
        self.assertEqual(len(found), 1, found)
        self.assertIn("'rate'", found[0])
        self.assertIn("Float", found[0])

    async def test_inside_tabs_and_operations_too(self):
        inherited = {"operations": [{"action": "add", "value": _field("rate", widget="Monetary")}]}
        self.assertEqual(len(check_monetary_widget_fields(inherited, FIELDS)), 1)
        tabs = [{"type": "tabs", "content": [{"type": "tab", "content": [_field("rate", widget="Monetary")]}]}]
        self.assertEqual(len(check_monetary_widget_fields(tabs, FIELDS)), 1)

    async def test_money_and_plain_numbers_are_clean(self):
        arch = [_field("total"), _field("total", widget="Monetary"), _field("rate"),
                _field("rate", widget="NumberInput")]
        self.assertEqual(check_monetary_widget_fields(arch, FIELDS), [])

    async def test_a_field_the_model_does_not_declare_is_left_to_other_checks(self):
        self.assertEqual(check_monetary_widget_fields([_field("ghost", widget="Monetary")], FIELDS), [])
