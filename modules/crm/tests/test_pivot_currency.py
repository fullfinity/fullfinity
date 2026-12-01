# SPDX-License-Identifier: Apache-2.0
"""Pivot values are currency-aware (the CRM pipeline is the canonical case).

A Monetary measure (opportunity_amount) is partitioned by its currency in the
pivot query, so build_pivot_tree combines each cell per currency and attaches the
resolved currency to every value:

  * a cell whose rows share ONE currency keeps that currency (symbol, position,
    rounding, separators) and reports the raw sum;
  * a cell spanning MULTIPLE currencies converts each subtotal to the active
    company's currency and combines (never a raw cross-currency SUM);
  * a non-monetary measure (Count) carries no currency.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module crm -k "test_pivot_currency"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import get_registry
from fullfinity.engine.api.api import fetch_model_data

MEASURE = "Sum_of_opportunity_amount"
TOTAL_KEY = f"_total_{MEASURE}"


class TestPivotCurrency(TestCase):
    async def _seed(self):
        Currency = get_model("Currency")
        Company = get_model("Company")
        CrmStage = get_model("CrmStage")
        CrmLead = get_model("CrmLead")

        usd = await Currency.create(name="USD", symbol="$", rounding=0.01, position="Before", active=True)
        eur = await Currency.create(name="EUR", symbol="€", rounding=0.01, position="After", active=True)
        company = await Company.filter().first()

        qualified = await CrmStage.create(name="Piv-Qualified", sequence=91)
        proposal = await CrmStage.create(name="Piv-Proposal", sequence=92)
        won = await CrmStage.create(name="Piv-Won", sequence=93)

        common = {"type": "Opportunity", "company": company.id}
        await CrmLead.create([
            # Qualified — homogeneous USD
            {"name": "PC-1", "stage": qualified.id, "currency": usd.id, "opportunity_amount": 100, **common},
            {"name": "PC-2", "stage": qualified.id, "currency": usd.id, "opportunity_amount": 200, **common},
            # Proposal — homogeneous EUR
            {"name": "PC-3", "stage": proposal.id, "currency": eur.id, "opportunity_amount": 40, **common},
            {"name": "PC-4", "stage": proposal.id, "currency": eur.id, "opportunity_amount": 60, **common},
            # Won — mixed USD + EUR
            {"name": "PC-5", "stage": won.id, "currency": usd.id, "opportunity_amount": 50, **common},
            {"name": "PC-6", "stage": won.id, "currency": eur.id, "opportunity_amount": 40, **common},
        ])
        return usd, eur, qualified, proposal, won

    async def _pivot(self, stage_ids, measure):
        tree, _ = await fetch_model_data(
            "CrmLead",
            filter_str=f"Q(stage__in={list(stage_ids)})",
            group_fields=[{"field": "stage"}],
            measure=measure,
            mode="pivot",
            model_registry=get_registry("CrmLead"),
            row_field_count=1,
        )
        return tree

    async def test_single_currency_cells_carry_their_currency(self):
        usd, eur, qualified, proposal, won = await self._seed()
        tree = await self._pivot([qualified.id, proposal.id, won.id], MEASURE)
        by_id = {n.get("id"): n for n in tree["rows"]}

        # Homogeneous USD cell — raw sum, dollar symbol before, cent rounding.
        qn = by_id[qualified.id]
        self.assertEqual(qn["values"][TOTAL_KEY], 300.0)
        cur = qn["value_currencies"][TOTAL_KEY]
        self.assertEqual(cur["symbol"], "$")
        self.assertEqual(cur["position"], "Before")
        self.assertEqual(cur["rounding"], 0.01)

        # Homogeneous EUR cell — symbol after.
        pn = by_id[proposal.id]
        self.assertEqual(pn["values"][TOTAL_KEY], 100.0)
        self.assertEqual(pn["value_currencies"][TOTAL_KEY]["symbol"], "€")
        self.assertEqual(pn["value_currencies"][TOTAL_KEY]["position"], "After")

    async def test_mixed_currency_cell_is_combined_and_resolved(self):
        usd, eur, qualified, proposal, won = await self._seed()
        tree = await self._pivot([qualified.id, proposal.id, won.id], MEASURE)
        by_id = {n.get("id"): n for n in tree["rows"]}

        # The mixed cell must NOT crash and must produce a numeric combined value
        # (converted to the presentation currency; falls back 1:1 without rates).
        wn = by_id[won.id]
        self.assertIsInstance(wn["values"][TOTAL_KEY], float)
        self.assertGreater(wn["values"][TOTAL_KEY], 0)
        # A currency key exists for the cell (dict when a presentation currency is
        # resolvable, else None) — the parallel map is always populated.
        self.assertIn(TOTAL_KEY, wn["value_currencies"])

        # Grand total spans currencies too — the total map is present.
        self.assertIn(TOTAL_KEY, tree["total_currencies"])
        self.assertIsInstance(tree["totals"][TOTAL_KEY], float)

    async def test_count_measure_has_no_currency(self):
        usd, eur, qualified, proposal, won = await self._seed()
        tree = await self._pivot([qualified.id, proposal.id, won.id], "Count")
        by_id = {n.get("id"): n for n in tree["rows"]}

        qn = by_id[qualified.id]
        self.assertEqual(qn["values"]["_total_Count"], 2)
        self.assertIsNone(qn["value_currencies"]["_total_Count"])
