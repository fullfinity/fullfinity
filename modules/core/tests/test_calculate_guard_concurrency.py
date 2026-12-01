# SPDX-License-Identifier: Apache-2.0
"""calculate_guard must isolate concurrent computations per Env.

The compute-recursion guard tracks "fields currently being computed" in a ContextVar set.
A ContextVar copy (asyncio ``gather``/``create_task``) shares the SAME set object by
reference, so two independently-spawned computations — e.g. concurrent cron jobs, each in
its own Env — used to cross-cancel: job A adds ``reserved_quantity`` to the shared set and
awaits its query, job B sees it "already active", gets ``proceed=False`` and SKIPS computing
the field, leaving it unhydrated for a dependent compute (``available_quantity`` <-
``reserved_quantity``) → a spurious "not hydrated". The guard key is scoped to the current
Env, which keeps in-Env cycle detection while making concurrent Envs independent.
"""

import asyncio

from fullfinity.engine.testing import TestCase
from fullfinity.engine.models import calculate_guard, _calculate_activates, _calculate_path
from fullfinity.engine.context import env_ctx


class TestCalculateGuardConcurrency(TestCase):
    async def test_concurrent_envs_do_not_cross_cancel(self):
        # Reproduce the scheduler shape: a parent context that already initialized the guard's
        # active-set (a real compute does this before spawning jobs), so the gather children
        # inherit the SAME set object by reference.
        tok_a = _calculate_activates.set(set())
        tok_p = _calculate_path.set([])
        try:
            results = {}

            async def compute(env_obj, tag):
                env_ctx.set(env_obj)  # each concurrent "job" runs in its own Env
                with calculate_guard("reserved_quantity") as proceed:
                    await asyncio.sleep(0.02)  # hold the guard open while the sibling enters
                    results[tag] = proceed

            env_a, env_b = object(), object()  # distinct identities = distinct Env scope
            await asyncio.gather(compute(env_a, "A"), compute(env_b, "B"))

            # Neither concurrent Env's compute may be skipped by the other's guard entry.
            self.assertTrue(results.get("A"), "env A's compute was wrongly skipped by env B's guard")
            self.assertTrue(results.get("B"), "env B's compute was wrongly skipped by env A's guard")
        finally:
            _calculate_activates.reset(tok_a)
            _calculate_path.reset(tok_p)

    async def test_in_env_recursion_still_detected(self):
        # The guard must still catch a genuine cycle: the SAME Env re-entering the SAME field.
        tok_a = _calculate_activates.set(set())
        tok_p = _calculate_path.set([])
        etok = env_ctx.set(object())
        try:
            with calculate_guard("margin") as outer:
                self.assertTrue(outer)
                with calculate_guard("margin") as inner:  # re-entrant within one Env
                    self.assertFalse(inner, "in-Env recursion should be detected (proceed=False)")
        finally:
            env_ctx.reset(etok)
            _calculate_activates.reset(tok_a)
            _calculate_path.reset(tok_p)
