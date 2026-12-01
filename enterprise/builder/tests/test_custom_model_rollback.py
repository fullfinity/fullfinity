# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A custom model a test created is gone for the next test — from the caches, not only the rows.

Creating a custom model recomposes the process-wide model cache and registry, and the rollback
that ends the test removes the rows, not those. The model stayed registered; later, a partial
rebuild from the database refreshed the cache without it and left the registry naming a model
with no class behind it — `UpdateOverrideProbeTest`, two shards and 200 classes away, failed on
`Model 'SelOpt10426' not found in cache`. The runner now rebuilds what a test swapped out.

The two methods run in name order: the first creates, the second looks.
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase

_NAME = "RollbackProbeModel"


class TestCustomModelRollback(TestCase):
    async def test_1_a_test_creates_a_custom_model(self):
        await get_model("CustomModel").create(name=_NAME, display_name="Rollback Probe")
        self.assertIn(_NAME, env_ctx.get().model_registry)

    async def test_2_the_next_test_no_longer_sees_it(self):
        env = env_ctx.get()
        self.assertNotIn(_NAME, env.model_registry, "the rolled-back custom model is still registered")
        self.assertNotIn(_NAME, env.model_cache, "the rolled-back custom model is still composed")
