# SPDX-License-Identifier: Apache-2.0
"""A pivot cell spanning two currencies, fed the values the DRIVER actually returns.

A SUM over a NUMERIC column arrives as `Decimal`, and everything downstream of it is
float — the exchange rates, the arithmetic, the JSON. Mixing the two raises
`TypeError: unsupported operand type(s) for *: 'decimal.Decimal' and 'float'` inside the
converter and takes the whole report down.

Lives in `invoicing`, not `core`: the multiply that blows up is inside `CurrencyRate`,
and with no converter registered (a core-only database) the conversion short-circuits and
the crash path is never entered. A version of this test in `core` passed against the
broken code — which is exactly the trap it exists to close.

Three places build these aggregate parts. The chart and list-group paths coerced theirs;
the pivot did not, so the same measure rendered fine in a list and crashed in a pivot.
"""

from datetime import date
from decimal import Decimal

from fullfinity.engine.api.api import build_pivot_tree
from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


REGISTRY = {"amount": {"type": "Monetary"}, "region": {"type": "Char"}}
MONEY = {"Sum_of_amount": "currency__id"}


class TestPivotMixedCurrencyDecimal(TestCase):
    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        CurrencyRate = get_model("CurrencyRate")

        cls.usd = await Currency.filter(name__eq="USD").include_archived().first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)
        cls.eur = await Currency.filter(name__eq="EUR").include_archived().first()
        if not cls.eur:
            cls.eur = await Currency.create(name="EUR", symbol="€", rounding=0.01, active=True)

        cls.company = await Company.create(name="Pivot Currency Co", currency=cls.usd.id)
        # A rate for each side, so the conversion is answerable and actually runs the
        # multiply. 1.0 for the company's own currency is the identity, not a guess.
        await CurrencyRate.create(currency=cls.eur.id, company=cls.company.id, date=date.today(), rate=1.10)
        await CurrencyRate.create(currency=cls.usd.id, company=cls.company.id, date=date.today(), rate=1.0)

    async def test_a_cell_spanning_two_currencies_combines_decimal_aggregates(self):
        instances = [
            {"region": "North", "currency__id": self.usd.id, "_pivot_cnt": 2,
             "Sum_of_amount": Decimal("100.00")},
            {"region": "North", "currency__id": self.eur.id, "_pivot_cnt": 1,
             "Sum_of_amount": Decimal("110.00")},
        ]
        with elevate(), as_company(self.company.id):
            tree = await build_pivot_tree(
                instances,
                group_fields=[{"field": "region"}],
                group_by_fields=["region"],
                measures=["Sum_of_amount"],
                row_field_count=1,
                model_registry=REGISTRY,
                money_measures=MONEY,
            )

        total = tree["totals"]["_total_Sum_of_amount"]
        self.assertIsInstance(total, float, "the pivot handed a Decimal back to the client")
        # 100 USD stays 100; 110 EUR at 1.10 against a USD company is 121.
        self.assertAlmostEqual(total, 221.00, places=2)

    async def test_a_single_currency_cell_still_returns_a_float(self):
        instances = [
            {"region": "South", "currency__id": self.usd.id, "_pivot_cnt": 3,
             "Sum_of_amount": Decimal("300.00")},
        ]
        with elevate(), as_company(self.company.id):
            tree = await build_pivot_tree(
                instances,
                group_fields=[{"field": "region"}],
                group_by_fields=["region"],
                measures=["Sum_of_amount"],
                row_field_count=1,
                model_registry=REGISTRY,
                money_measures=MONEY,
            )
        total = tree["totals"]["_total_Sum_of_amount"]
        self.assertIsInstance(total, float)
        self.assertAlmostEqual(total, 300.00, places=2)
