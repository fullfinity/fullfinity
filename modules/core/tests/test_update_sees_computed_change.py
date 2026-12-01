# SPDX-License-Identifier: Apache-2.0
"""`update()` intercepts ALL updates — including a stored calculated field being derived.

This pins a promise the docs make and the engine once broke in silence. A batched write path was
added around `update()` for computed fields, guarded only against automation RULES and not against
an `update()` override — so a module that overrode `update()` to watch a derived value was simply
never called. Nothing raised; the feature just did nothing. Two shipped features were built on that
promise before anyone noticed.

`_overrides_update()` is what re-declares it: any shortcut past `update()` must consult it, or the
shortcut silently un-declares the promise again. A future optimisation will look correct and pass
its own tests. This is what notices.

The end-to-end proof — a payment reconciling several models away arriving as `payment_status` in
an override's `vals` — lives where a real invoice can be built: `accounting/tests/
test_commission_triggers.py` and `partner_program/tests/test_invoice_commission.py`. Both fail
outright if this mechanism regresses. What is pinned HERE is the engine primitive they rest on.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


def _declares_update(model_class):
    """Independent answer to the same question, computed the obvious slow way."""
    return any(
        "update" in klass.__dict__
        for klass in model_class.__mro__
        if klass.__name__ != "Model"
    )


class UpdateOverrideProbeTest(TestCase):
    async def test_the_probe_agrees_with_the_mro_for_every_model(self):
        """The probe caches, so a wrong answer sticks for the life of the process.

        Wrong in one direction (False for a model that DOES override) is the silent one: the
        engine keeps its batched write and the override never fires. Wrong in the other costs
        only speed. Checked across every registered model rather than a sample, because the
        interesting cases are the composed ones — a model whose `update()` arrives from an
        `__inherit__` fragment in another module, which is how most of them get one.
        """
        checked = 0
        mismatched = []
        for name in sorted(_model_names()):
            model_class = get_model(name)
            expected = _declares_update(model_class)
            if model_class._overrides_update() != expected:
                mismatched.append(name)
            checked += 1

        self.assertGreater(checked, 50, "the registry did not load; this test proved nothing")
        self.assertEqual(mismatched, [], "the probe disagrees with the MRO for these models")

    async def test_a_model_extended_by_an_inherit_fragment_is_detected(self):
        """The case that matters. A module contributes `update()` via `__inherit__`, so the
        declaration is not in the base model's own class body — it arrives through composition,
        and a probe that only looked at the declaring class would miss every real hook."""
        overriding = [
            name for name in _model_names()
            if _declares_update(get_model(name))
        ]
        self.assertTrue(
            overriding,
            "no model in this database declares update(); the probe cannot be exercised",
        )
        for name in overriding:
            self.assertTrue(get_model(name)._overrides_update(), name)

    async def test_a_model_with_no_override_reports_false(self):
        """Batching must stay in place for the models nobody hooked — otherwise every model in
        the system pays the un-batched write for a hook that does not exist."""
        plain = [
            name for name in _model_names()
            if not _declares_update(get_model(name))
        ]
        self.assertTrue(plain, "every model declares update(); the fast path is dead")
        for name in plain:
            self.assertFalse(get_model(name)._overrides_update(), name)

    async def test_the_probe_is_cached_on_the_class(self):
        """It is consulted on hot cascade paths; an MRO walk per call is not acceptable."""
        model_class = get_model(sorted(_model_names())[0])
        model_class._overrides_update()
        self.assertIn("_update_override_cached", model_class.__dict__)


def _model_names():
    """Every model name registered in this database."""
    from fullfinity.engine.context import env_ctx

    return list(env_ctx.get().model_cache.keys())
