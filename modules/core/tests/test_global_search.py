# SPDX-License-Identifier: Apache-2.0
"""Global search (the app launcher's record results) — every searchable model answers. (That a
model the user may not read is left out is pinned in crm's test_lead_global_search.py, where a
role without the model exists.)

The endpoint used to wrap each model's search in `except Exception: continue`, so a model whose
search raised was skipped and the launcher said "No results found" — a bug indistinguishable
from an empty answer. Access is now asked up front (`global_search_models`) and nothing is
caught, which makes a broken search an error; this file is what turns that error into a failed
build instead of a failed request.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k global_search
"""

from fullfinity.engine.base import *
from fullfinity.engine.api.api import global_search_models, global_search_results
from fullfinity.engine.context import env_ctx
from fullfinity.engine.fields import model_label
from fullfinity.engine.testing import TestCase


class TestGlobalSearch(TestCase):
    async def test_every_searchable_model_finds_a_record_by_its_name(self):
        """Each model declaring `_global_search` is searched, and a record is found by its own display
        name. A model with no rows still has its search run."""
        models = await global_search_models(env_ctx.get())
        self.assertIn("Contact", {m.__name__ for m in models})
        for model_class in models:
            name = model_class.__name__
            record = await model_class.filter().first()
            if record is None:
                await global_search_results("a")
                continue
            display = (await record.get_display_name() or "").strip()
            if not display:
                continue
            results = await global_search_results(display, limit=200)
            found = {r["id"] for r in results.get(name, {}).get("records", [])}
            self.assertIn(
                record.id, found,
                f"{name}: searching {display!r} did not find record {record.id}",
            )
            self.assertEqual(results[name]["label"], model_label(model_class))

    async def test_results_are_limited_per_model(self):
        results = await global_search_results("a")
        for name, group in results.items():
            self.assertLessEqual(len(group["records"]), 5, name)
