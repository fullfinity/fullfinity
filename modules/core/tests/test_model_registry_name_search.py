# SPDX-License-Identifier: Apache-2.0
"""
A "pick a model" dropdown (automation target, cron model, report action, saved filter,
access right…) is a DataCombo bound to a ManyToOne("ModelRegistry"). It resolves its options
through ModelRegistry.name_search, which must hide the models a user can never sensibly pick:

- through tables — internal M2M join tables, never user-pickable in ANY combo (always hidden);
- transient models — wizards/overviews with no persisted records (hidden by default; a picker
  that legitimately targets one opts back in via ctx {include_transient: true}).

Regression for the combos leaking transient + through-table registry rows.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import elevate
from fullfinity.engine.context import name_search_ctx


class TestModelRegistryNameSearch(TestCase):
    async def setUp(self):
        await super().setUp()
        admin = await self.ensure_admin_user()
        self.act_as(admin)

    async def _names(self, **kwargs):
        Registry = get_model("ModelRegistry")
        rows = await Registry.name_search(**kwargs)
        return {r.name for r in rows}

    async def test_persisted_models_are_pickable(self):
        with elevate():
            names = await self._names(term="Contact", limit=50)
        self.assertIn("Contact", names)

    async def test_through_tables_always_hidden(self):
        with elevate():
            Registry = get_model("ModelRegistry")
            through = await Registry.filter(is_through_table=True).first()
            if not through:
                self.skipTest("no through-table registered in this DB")
            # Even asking to include transient must not surface a through table.
            token = name_search_ctx.set({"include_transient": True})
            try:
                names = await self._names(limit=1000)
            finally:
                name_search_ctx.reset(token)
            self.assertNotIn(through.name, names, "through tables are never user-pickable")

    async def test_transient_hidden_by_default_and_opt_in(self):
        with elevate():
            Registry = get_model("ModelRegistry")
            # Configuration is a core transient model — present in every DB.
            transient = await Registry.filter(name="Configuration").first()
            self.assertIsNotNone(transient)
            self.assertTrue(transient.is_transient, "Configuration must be transient")

            default_names = await self._names(limit=1000)
            self.assertNotIn(
                "Configuration", default_names, "transient models are hidden from a plain picker"
            )

            token = name_search_ctx.set({"include_transient": True})
            try:
                opted_in = await self._names(limit=1000)
            finally:
                name_search_ctx.reset(token)
            self.assertIn(
                "Configuration",
                opted_in,
                "a picker that opts in with ctx include_transient must see transient models",
            )
