# SPDX-License-Identifier: Apache-2.0
"""The static build-time gate over Monetary/currency pairing (engine/monetary_currency_gate.py).

`UiView._validate_view` is the authoritative check, but it needs a live database — so without
a static gate the first thing to notice a Form showing an amount with no currency field is an
INSTALL dying. That is not hypothetical: `appointment_type_form_view` shipped that way and
aborted a full 187-module install before it reached a single sequence.

The value of this gate is entirely in matching the runtime rule's SHAPE. A version that
merely looks for "Monetary field present, currency absent" reports 142 views, of which one is
real: the rule is Form-only, resolves the root of a nested currency path, counts the whole
inheritance chain, triggers on field nodes rather than any name binding, and skips an amount
that declares no currency field at all. Each of those is one test below, because a gate that
over-reports gets switched off and stops protecting anything.

Exercised against a synthetic module tree in a temp directory rather than the real repo: a
gate asserted only against current source proves nothing once the source is fixed, and
mutating real files to test it is how you break someone else's running upgrade.
"""

import os
import tempfile

from fullfinity.engine.monetary_currency_gate import check_monetary_currency_fields
from fullfinity.engine.testing import TestCase

MODEL_SRC = '''
from fullfinity.engine.base import *


class Invoice(Model):
    _verbose_name = "Invoice"
    name = Char(max_length=64, description="Name")
    total = Monetary(description="Total", currency_field="currency")
    company_total = Monetary(description="Company Total", currency_field="company__currency")
    # No currency_field: the constructor default is None, so the runtime skips the check.
    freeform = Monetary(description="Freeform")
    currency = ManyToOne("Currency", related_name="invoices", description="Currency")
    company = ManyToOne("Company", related_name="invoices", description="Company")
'''


def _module(root, name, deps, model_src, views):
    d = os.path.join(root, "fullfinity", "modules", name)
    os.makedirs(os.path.join(d, "models"), exist_ok=True)
    os.makedirs(os.path.join(d, "views"), exist_ok=True)
    with open(os.path.join(d, "manifest.yaml"), "w") as fh:
        fh.write(f"name: {name}\nidentifier: {name}\ncategory: module_category_tools\n"
                 f"publisher: t\nrequires_engine: 1\nversion: '1.0'\n"
                 f"dependencies:\n" + "".join(f"- {x}\n" for x in deps))
    with open(os.path.join(d, "models", "m.py"), "w") as fh:
        fh.write(model_src)
    with open(os.path.join(d, "views", "v.yaml"), "w") as fh:
        fh.write(views)


def _form(arch_nodes, identifier="invoice_form_view"):
    return (f"- data_type: UiView\n  identifier: {identifier}\n  type: Form\n"
            f"  model: Invoice\n  arch:\n" + arch_nodes)


AMOUNT = "  - type: field\n    name: total\n    properties:\n      widget: Monetary\n"
CURRENCY_HIDDEN = "  - type: field\n    name: currency\n    properties:\n      visible: false\n"


class MonetaryCurrencyGateTest(TestCase):
    def _run(self, views, extra=None):
        with tempfile.TemporaryDirectory() as root:
            _module(root, "base_mod", [], MODEL_SRC, views)
            if extra:
                _module(root, "ext_mod", ["base_mod"], "\n", extra)
            return check_monetary_currency_fields(root)

    async def test_a_form_showing_an_amount_without_its_currency_is_flagged(self):
        found = self._run(_form(AMOUNT))
        self.assertEqual(len(found), 1, found)
        self.assertIn("'total'", found[0])
        self.assertIn("'currency'", found[0])

    async def test_carrying_the_currency_hidden_is_clean(self):
        self.assertEqual(self._run(_form(AMOUNT + CURRENCY_HIDDEN)), [])

    async def test_the_rule_is_form_only(self):
        """A List column resolves currency per row, so the runtime deliberately exempts it.
        Applying the rule everywhere would report 142 views in the real tree."""
        listview = ("- data_type: UiView\n  identifier: invoice_list_view\n  type: List\n"
                    "  model: Invoice\n  arch:\n" + AMOUNT)
        self.assertEqual(self._run(listview), [])

    async def test_a_nested_currency_path_needs_only_its_root(self):
        """`company__currency` is satisfied by having `company` in the view."""
        arch = ("  - type: field\n    name: company_total\n    properties:\n      widget: Monetary\n"
                "  - type: field\n    name: company\n    properties:\n      visible: false\n")
        self.assertEqual(self._run(_form(arch)), [])

    async def test_an_amount_declaring_no_currency_field_is_not_a_violation(self):
        """`Monetary()` with no currency_field resolves falsy at runtime and is skipped —
        the author opted out, and reporting it would be inventing a rule."""
        arch = "  - type: field\n    name: freeform\n    properties:\n      widget: Monetary\n"
        self.assertEqual(self._run(_form(arch)), [])

    async def test_a_link_button_to_an_amount_is_not_a_display(self):
        """The rule lives in the field-node branch. A linkButton binds by name — it lands in
        the lookup set but is not a Monetary display. Conflating the two reported the scrap
        order and CRM pipeline forms, both of which install fine."""
        arch = "  - type: linkButton\n    name: total\n    properties:\n      label: Total\n"
        self.assertEqual(self._run(_form(arch)), [])

    async def test_an_inheriting_form_is_covered_by_its_base(self):
        """The runtime unions a view's fields with its ancestors', so a view contributing an
        amount to a base form that already carries the currency is fine. Checking a view in
        isolation reported seven good views."""
        base = _form(CURRENCY_HIDDEN)
        ext = ("- data_type: UiView\n  identifier: invoice_form_ext\n"
               "  inherited_view: invoice_form_view\n  arch:\n    operations:\n"
               "    - action: add\n      target:\n        field: currency\n"
               "      position: after\n      value:\n        type: field\n        name: total\n"
               "        properties:\n          widget: Monetary\n")
        self.assertEqual(self._run(base, extra=ext), [])

    async def test_an_inheriting_form_whose_base_lacks_the_currency_is_still_flagged(self):
        """The chain must not be a blanket excuse — if nobody carries it, it is still broken."""
        base = _form("  - type: field\n    name: name\n")
        ext = ("- data_type: UiView\n  identifier: invoice_form_ext\n"
               "  inherited_view: invoice_form_view\n  arch:\n    operations:\n"
               "    - action: add\n      target:\n        field: name\n"
               "      position: after\n      value:\n        type: field\n        name: total\n"
               "        properties:\n          widget: Monetary\n")
        found = self._run(base, extra=ext)
        self.assertEqual(len(found), 1, found)
        self.assertIn("invoice_form_ext", found[0])

    async def test_the_repo_itself_is_clean(self):
        repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))))
        self.assertEqual(check_monetary_currency_fields(repo), [])
