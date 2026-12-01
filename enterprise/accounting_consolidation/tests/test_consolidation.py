# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Consolidation engine tests.

The canonical demo scenario (a domestic parent + an 80%-owned foreign subsidiary
whose books move against the presentation currency over the period) is the fixture:
it exercises the whole pipeline — translation, CTA, intercompany elimination and
NCI — in one balanced worksheet. The core invariant is that after every step the
worksheet ties out (assets = liabilities + equity + result), which the tests assert
directly, plus that translation and minority ownership actually produce a CTA and an
NCI figure (not silently zero).

Run:
    ./fullfinity-server -c config.yaml -db <db> test --module accounting_consolidation
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, elevate
from fullfinity.engine.context import env_ctx
from fullfinity.engine.middleware import set_param


class ConsolidationTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        # Build the demo group/run in this ephemeral DB (the canonical scenario).
        await set_param("demo", "true")
        from fullfinity.enterprise.accounting_consolidation._demo import seed_demo
        with elevate():
            await seed_demo(env_ctx.get())

    async def _run(self):
        # Return the demo run, ensuring it is computed (each test method runs in its
        # own rolled-back savepoint, so recompute here keeps every test independent).
        run = await get_model("ConsolidationRun").filter(name="Group Consolidation — H1").first()
        if run and run.state != "Computed":
            await run.action_compute()
            run = await get_model("ConsolidationRun").filter(id=run.id).first()
        return run

    async def test_demo_scenario_seeded(self):
        run = await self._run()
        self.assertIsNotNone(run, "demo consolidation run should be seeded")
        group = await get_model("ConsolidationGroup").filter(name="Meridian Group").first()
        self.assertIsNotNone(group)
        entities = await get_model("ConsolidationEntity").filter(group__id=group.id).all()
        self.assertEqual(len(entities), 2)
        # One of them is a partially-owned foreign subsidiary.
        self.assertTrue(any(e.ownership_percent < 100 for e in entities))

    async def test_run_is_computed_and_balances(self):
        run = await self._run()
        self.assertEqual(run.state, "Computed")
        self.assertTrue(run.is_balanced, "consolidated worksheet must tie out")
        # Assets = Liabilities + Equity + Net result (P&L not yet closed to reserves).
        self.assertTrue(
            abs(run.total_assets - (run.total_liabilities + run.total_equity + run.net_income)) < 1.0
        )

    async def test_worksheet_sums_to_zero(self):
        run = await self._run()
        lines = await get_model("ConsolidationLine").filter(run__id=run.id).all()
        self.assertTrue(lines)
        self.assertTrue(abs(sum(l.amount_group for l in lines)) < 1.0)

    async def test_translation_produces_cta(self):
        run = await self._run()
        # The subsidiary's rates move over the period, so a non-zero CTA must arise.
        self.assertTrue(abs(run.cta_amount) > 0.5)

    async def test_partial_ownership_produces_nci(self):
        run = await self._run()
        self.assertTrue(abs(run.nci_amount) > 0.5)

    async def test_recompute_is_idempotent(self):
        Run = get_model("ConsolidationRun")
        run = await self._run()
        await run.action_reset()
        run = await Run.filter(id=run.id).first()
        self.assertEqual(run.state, "Draft")
        self.assertEqual(len(await get_model("ConsolidationLine").filter(run__id=run.id).all()), 0)
        await run.action_compute()
        run = await Run.filter(id=run.id).first()
        self.assertEqual(run.state, "Computed")
        self.assertTrue(run.is_balanced)

    async def test_consolidated_balance_sheet_ties(self):
        run = await self._run()
        from fullfinity.enterprise.accounting_consolidation.models._engine import build_consolidated_report
        bs = await build_consolidated_report(run, "Balance Sheet")
        sec = {s["label"]: s["amount"] for s in bs["sections"]}
        self.assertTrue(abs(sec["Assets"] - (sec["Liabilities"] + sec["Equity"])) < 1.0)

    async def test_consolidated_income_statement_net_profit(self):
        run = await self._run()
        from fullfinity.enterprise.accounting_consolidation.models._engine import build_consolidated_report
        pl = await build_consolidated_report(run, "Profit & Loss")
        net = next(s["amount"] for s in pl["sections"] if s["label"] == "Net Profit")
        self.assertTrue(abs(net - run.net_income) < 1.0)

    async def test_worksheet_builder_columns_and_ties(self):
        run = await self._run()
        from fullfinity.enterprise.accounting_consolidation.models._engine import build_consolidation_worksheet
        ws = await build_consolidation_worksheet(run)

        # Multi-column tree payload: a Consolidated column, emphasised and last.
        self.assertEqual(ws["format"], "Tree")
        cols = ws["columns"]
        self.assertEqual(cols[-1]["key"], "consolidated")
        self.assertTrue(cols[-1].get("emphasis"))
        # Two subsidiaries → two entity columns, plus the group-level steps the demo produces.
        entity_cols = [c for c in cols if c["key"].startswith("company_")]
        self.assertEqual(len(entity_cols), 2)
        keys = {c["key"] for c in cols}
        self.assertIn("cta", keys)   # translation adjustment arises in the demo
        self.assertIn("nci", keys)   # partially-owned subsidiary

        col_keys = [c["key"] for c in cols]
        # Every account row: entity + step columns sum to its Consolidated cell.
        for section in ws["sections"]:
            for node in section["children"]:
                v = node["values"]
                parts = sum(v[k] for k in col_keys if k != "consolidated")
                self.assertAlmostEqual(parts, v["consolidated"], places=1,
                                       msg=f"row {node['label']} columns must sum to Consolidated")
            # Section subtotal Consolidated == sum of its children's Consolidated.
            child_total = sum(n["values"]["consolidated"] for n in section["children"])
            self.assertAlmostEqual(section["values"]["consolidated"], child_total, places=1)

        # Whole sheet ties out (trial balance: debits = credits) and is flagged balanced.
        grand = sum(s["values"]["consolidated"] for s in ws["sections"])
        self.assertTrue(abs(grand) < 1.0)
        self.assertTrue(ws["balanced"])

    async def test_account_type_classification_is_exhaustive(self):
        # Every account type must fall into exactly one consolidation class, or its
        # balances would be silently translated at the wrong rate / dropped.
        from fullfinity.modules.invoicing.models.account import ACCOUNT_TYPES
        from fullfinity.enterprise.accounting_consolidation.models import _engine as E
        classes = [E.ASSET_TYPES, E.LIABILITY_TYPES, E.EQUITY_TYPES, E.CYE_TYPES, E.PL_TYPES]
        union = set().union(*classes)
        self.assertEqual(set(ACCOUNT_TYPES), union, "every account type must be classified")
        # Disjoint: no type in two classes.
        for i, a in enumerate(classes):
            for b in classes[i + 1:]:
                self.assertFalse(a & b, "account-type classes must be disjoint")
