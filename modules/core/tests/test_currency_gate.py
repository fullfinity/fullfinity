# SPDX-License-Identifier: Apache-2.0
"""The currency gate — money may not cross a record boundary unconverted.

`Monetary(currency_field=...)` declares which currency an amount is held in, and nothing
checks it on assignment. So taking a product's price straight onto an order line reads
perfectly well and is wrong the moment the two differ — quietly, because the figure is
plausible and every total raised from it inherits it without complaint. Eight apps wrote that
line independently before the gate existed.

It has to be a build-time check rather than a runtime one: by the time a price is assigned it
is a bare float carrying no record of where it came from, so only reading the source can see
the crossing.

These tests pin its behaviour: the shipped repo is clean, the scanner flags the real shape,
it does NOT flag the idioms that are same-currency by construction, and the allowlist can
only shrink.
"""

import os
import tempfile

import fullfinity
from fullfinity.engine.testing import TestCase
from fullfinity.engine import currency_crossing_gate as gate


def _repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _scan_source(source: str):
    """Run the gate over one throwaway module in a throwaway REPO ROOT.

    Not a temp dir inside the real tree: a probe file there is visible to every other gate
    while it exists, and a crashed run would leave it behind.
    """
    with tempfile.TemporaryDirectory() as root:
        package = os.path.join(root, "fullfinity", "modules", "probe", "models")
        os.makedirs(package)
        with open(os.path.join(package, "probe.py"), "w", encoding="utf-8") as handle:
            handle.write(source)
        return gate.check_currency_crossings(root)


_MODEL = '''
from fullfinity.engine.base import *


class Order(Model):
    _verbose_name = "Order"
    currency = ManyToOne("Currency", related_name="probe_orders", on_delete="SET NULL")
    unit_price = Monetary(default=0.0, currency_field="currency")
    cost = Monetary(default=0.0, currency_field="currency")
    total = Monetary(default=0.0, currency_field="currency")
'''


class TestCurrencyGate(TestCase):

    def test_repo_is_clean(self):
        """Every crossing either converts or is on the ratchet."""
        self.assertEqual(gate.check_currency_crossings(_repo_root()), [])

    def test_it_flags_a_price_taken_from_another_record(self):
        violations = _scan_source(_MODEL + '''
    async def on_product_change(self):
        self.unit_price = await self.variant.get_sale_price()
''')
        self.assertEqual(len(violations), 1, violations)
        self.assertIn("unit_price", violations[0])
        self.assertIn("get_sale_price", violations[0])

    def test_it_flags_a_monetary_field_read_off_another_record(self):
        """Not just accessor calls — money is money however it is reached."""
        violations = _scan_source(_MODEL + '''
    async def seed(self, other):
        self.cost = other.unit_price
''')
        self.assertEqual(len(violations), 1, violations)

    def test_it_flags_the_create_vals_shape_too(self):
        """The programmatic path fills the same fields the form fills."""
        violations = _scan_source(_MODEL + '''
    async def create(cls, records):
        for record in records:
            record["unit_price"] = await variant.get_sale_price()
''')
        self.assertEqual(len(violations), 1, violations)

    def test_it_does_not_flag_a_converted_price(self):
        """Passing through the seam is the whole point of the rule."""
        self.assertEqual(_scan_source(_MODEL + '''
    async def on_product_change(self):
        self.unit_price = await self.variant.get_sale_price_in(self.currency)
'''), [])

    def test_it_does_not_flag_a_parent_totalling_its_own_children(self):
        """A child's currency MIRRORS its parent's, so a rollup crosses nothing.

        Without this the gate would tell every document model in the product that summing its
        own lines is a bug, and an allowlist that large teaches people to ignore it.
        """
        self.assertEqual(_scan_source(_MODEL + '''
    async def compute_totals(self):
        for record in self:
            record.total = sum(l.unit_price or 0 for l in record.lines or [])
'''), [])

    def test_it_does_not_flag_the_records_own_fields(self):
        self.assertEqual(_scan_source(_MODEL + '''
    async def compute_totals(self):
        for record in self:
            record.total = (record.unit_price or 0) + (record.cost or 0)
'''), [])

    def test_there_is_no_allowlist(self):
        """The list is EMPTY, and that is the point.

        A gate carrying permitted violations is a door, and a long list of them teaches
        people that the gate cries wolf — which is worse than not having it. Every site it
        found was either converted through the seam or was the gate's own imprecision, and
        the imprecision was fixed rather than recorded.

        If you are here because you added an entry: convert through `amount_in(...)` (or
        `variant.price_in(...)`) instead. If the two sides genuinely share a currency, say so
        where the value is read — an amount whose currency is obvious to you is not obvious to
        the next person, and it is exactly the assumption that made this bug eight times.
        """
        self.assertEqual(
            gate.ALLOWLIST, frozenset(),
            "the currency gate has no permitted violations — convert at the seam instead",
        )
