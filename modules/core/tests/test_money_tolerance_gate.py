# SPDX-License-Identifier: Apache-2.0
"""The money-tolerance gate (`check --only money-tolerance`, engine/money_tolerance_gate.py).

"Is this amount nothing?" is `money_is_zero(amount, currency)`. These pin that the shipped
tree holds no new fixed-tolerance site, that the allowlist only shrinks, and that the scanner
sees each shape (and not a stated precision).

Run: ./fullfinity-server -c config.yaml test --module core -k test_money_tolerance_gate
"""

import os

import fullfinity
from fullfinity.engine import money_tolerance_gate as gate
from fullfinity.engine.testing import TestCase


def _repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


class TestMoneyToleranceGate(TestCase):
    def test_repo_is_clean(self):
        """No file grows a site, and no allowance overstates what is left."""
        self.assertEqual(gate.check_money_tolerance(_repo_root()), [])

    def test_the_allowlist_holds_no_money_outside_the_costing_files(self):
        """What is left is a rate, a percentage, a migration, a quantity — or the one cost
        layer comparison owned by the costing work. Adding money here is the regression."""
        self.assertEqual(
            sorted(path for path in gate.ALLOWED if "/inventory/" not in path and "rental_inventory" not in path),
            sorted([
                "fullfinity/modules/l10n_in_payroll/models/_india.py",
                "fullfinity/modules/invoicing/models/tax.py",
                "fullfinity/modules/core/migrations.py",
            ]),
        )

    def test_scanner_sees_each_shape(self):
        source = (
            "from fullfinity.engine.utils import is_zero, compare\n"
            "a = 0.005\n"
            "if abs(x) < 0.01:\n    pass\n"
            "if is_zero(\n    y\n):\n    pass\n"
            "if is_zero(y, rounding=0.001) or is_zero(r, digits=6):\n    pass\n"
            "rate = 0.01 * 3\n"
            "same = compare(p, q, rounding=0.01) == 0\n"
        )
        self.assertEqual(sorted(gate.tolerance_sites(source)), [2, 3, 5, 12])


class TestRoundRatchet(TestCase):
    """Python's `round(x, n)` is counted per file — money rounds half up through round_money,
    and round() cannot be told from an hour count by reading it."""

    def test_scanner_sees_round_with_digits(self):
        source = ("a = round(x, 2)\nb = round(y, digits)\nc = round_money(z, cur)\nd = round(w)\n"
                  "e = round_float(v, rounding=0.001)\n")
        self.assertEqual(sorted(gate.round_sites(source)), [1, 2])

    def test_the_money_paths_fixed_here_hold_none(self):
        """Posting, payment and surcharge code states money to its currency's step; a
        round(x, 2) coming back to any of them is a deliberate allowlist entry."""
        for path in (
            "fullfinity/enterprise/hr_payroll_accounting/models/payslip_accounting.py",
            "fullfinity/enterprise/commission_payroll/models/payslip_commission.py",
            "fullfinity/modules/hr_payroll/models/payroll_overview.py",
            "fullfinity/modules/online_payment/models/payment_transaction.py",
            "fullfinity/modules/online_payment/models/payment_integration.py",
            "fullfinity/modules/online_payment/models/payment_method_charge.py",
            "fullfinity/modules/online_payment/routes/payment.py",
            "fullfinity/modules/fleet/models/equipment_fleet.py",
            "fullfinity/modules/fleet/models/fleet_overview.py",
            "fullfinity/modules/sale_inventory_accounting/models/_recognition_engine.py",
            "fullfinity/modules/purchase_inventory_accounting/models/_variance_engine.py",
            "fullfinity/modules/hr_expense/models/expense.py",
            "fullfinity/enterprise/subscriptions/models/subscription.py",
            "fullfinity/enterprise/accounting/models/_report_engine.py",
            "fullfinity/enterprise/accounting/models/bank_statement_import_wizard.py",
            "fullfinity/modules/invoicing/models/report_wizards.py",
            "fullfinity/enterprise/integration_amazon/models/_sp_api.py",
        ):
            self.assertNotIn(path, gate.ROUND_ALLOWED)


class TestMinorUnits(TestCase):
    """`to_minor_units` follows the currency's own decimals — never a hard-coded 100."""

    def test_minor_units_follow_the_currency(self):
        from fullfinity.engine.utils import from_minor_units, money_digits, to_minor_units

        class Currency:
            def __init__(self, rounding):
                self.rounding = rounding

        usd, bhd, jpy = Currency(0.01), Currency(0.001), Currency(1.0)
        self.assertEqual([money_digits(c) for c in (usd, bhd, jpy)], [2, 3, 0])
        self.assertEqual(to_minor_units(0.1 + 0.2, usd), 30)
        self.assertEqual(to_minor_units(10.005, usd), 1001)  # half up, not 1000
        self.assertEqual(to_minor_units(99.99, bhd), 99990)
        self.assertEqual(to_minor_units(1000.0, jpy), 1000)
        self.assertEqual(from_minor_units(99990, bhd), 99.99)
        self.assertEqual(from_minor_units(1000, jpy), 1000.0)
