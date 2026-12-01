# SPDX-License-Identifier: Apache-2.0
"""The currency-answer gate — every amount has a currency that cannot be left blank.

A Monetary takes its symbol and its rounding from its currency. When the currency resolves to
nothing the amount renders as a bare number at two decimals, and nothing anywhere says so —
which is how a dozen models shipped that way at once. These pin the gate: the shipped tree is
clean, each way of leaving a currency without an answer is caught, and each way of giving one
is accepted.
"""

import os
import tempfile

import fullfinity
from fullfinity.engine.testing import TestCase
from fullfinity.engine import monetary_currency_answer_gate as gate


def _repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _scan(source: str):
    """Run the gate over one throwaway module in a throwaway repo root — never a probe file
    inside the real tree, which every other gate would see while it exists."""
    with tempfile.TemporaryDirectory() as root:
        package = os.path.join(root, "fullfinity", "modules", "probe", "models")
        os.makedirs(package)
        with open(os.path.join(package, "probe.py"), "w", encoding="utf-8") as handle:
            handle.write("from fullfinity.engine.base import *\n\n" + source)
        return gate.check_monetary_currency_answers(root)


class TestMonetaryCurrencyAnswerGate(TestCase):

    def test_repo_is_clean(self):
        self.assertEqual(gate.check_monetary_currency_answers(_repo_root()), [])

    def test_a_currency_nobody_is_obliged_to_fill_is_caught(self):
        found = _scan('''
class Card(Model):
    currency = ManyToOne("Currency", related_name="cards", on_delete="SET NULL")
    balance = Monetary(currency_field="currency")
''')
        self.assertEqual(len(found), 1)
        self.assertIn("Card.balance", found[0])

    def test_an_amount_with_no_currency_field_is_caught(self):
        found = _scan('''
class Line(Model):
    price = Monetary(default=0.0)
''')
        self.assertEqual(len(found), 1)
        self.assertIn("no `currency_field`", found[0])

    def test_a_derived_currency_through_an_optional_link_is_caught(self):
        found = _scan('''
class Doc(Model):
    currency = ManyToOne("Currency", related_name="docs", on_delete="RESTRICT", required=True)

class Row(Model):
    doc = ManyToOne("Doc", related_name="rows", on_delete="CASCADE")
    currency = ManyToOne("Currency", related_name="rows", related_field="doc__currency",
                         store=False, on_delete="SET NULL")
    amount = Monetary(currency_field="currency")
''')
        self.assertEqual(len(found), 1)
        self.assertIn("'Row.doc' can be left blank", found[0])

    def test_each_way_of_giving_an_answer_passes(self):
        self.assertEqual(_scan('''
class Doc(Model):
    currency = ManyToOne("Currency", related_name="docs", on_delete="RESTRICT", required=True)
    total = Monetary(currency_field="currency")

class Row(Model):
    doc = ManyToOne("Doc", related_name="rows", on_delete="CASCADE", required=True)
    currency = ManyToOne("Currency", related_name="rows", related_field="doc__currency",
                         store=False, on_delete="SET NULL")
    amount = Monetary(currency_field="currency")

class Card(Model):
    currency = ManyToOne("Currency", related_name="cards", on_delete="RESTRICT",
                         default=lambda self: get_company_currency(self))
    balance = Monetary(currency_field="currency")

class Report(Model):
    currency = ManyToOne("Currency", related_name="reports", calculate="compute_currency",
                         store=False, on_delete="SET NULL")
    value = Monetary(currency_field="currency")

class Wizard(Model):
    _transient = True
    currency = ManyToOne("Currency", related_name="wizards", on_delete="SET NULL")
    amount = Monetary(currency_field="currency")

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        defaults["currency"] = None
        return defaults
'''), [])

    def test_a_default_get_assignment_counts_only_on_a_transient(self):
        """A persisted record is created by every path, not just the form `_default_get`
        seeds — an import or an API create never sees it."""
        found = _scan('''
class Stored(Model):
    currency = ManyToOne("Currency", related_name="stored", on_delete="SET NULL")
    amount = Monetary(currency_field="currency")

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        defaults["currency"] = None
        return defaults
''')
        self.assertEqual(len(found), 1)
