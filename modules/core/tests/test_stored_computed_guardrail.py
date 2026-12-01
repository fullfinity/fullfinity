# SPDX-License-Identifier: Apache-2.0
"""Regression: composition-time validation must reject a store=True computed field that
declares no @Model.calculate() dependencies (it would compute once and then freeze, going
stale when its inputs change). Guards the check in Env._validate_all_models — kept there
(not in the metaclass) so it sees the fully composed model and catches an __inherit__
override that flips a field's `store`.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import Integer, OneToMany
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import ORMError


class StoredComputedGuardrailTest(TestCase):
    def _make_probe(self, *, store, deps):
        """A throwaway model-like class with one computed field. `deps` mimics the
        @Model.calculate(*deps) decorator: None = no decorator, () = empty, tuple = declared."""

        def _compute(self):  # pragma: no cover - never actually run
            pass

        if deps is not None:
            _compute.calculate_dependencies = deps

        return type(
            "GuardrailProbe",
            (),
            {
                "_table_name": "guardrail_probe",
                "_verbose_name": "Guardrail Probe",
                "_is_through_table": False,
                "_fields": {"total": Integer(calculate="_compute", store=store)},
                "_compute": _compute,
            },
        )

    def _validate_only(self, probe):
        """Run _validate_all_models against a cache containing just the probe, then restore."""
        env = env_ctx.get()
        saved = env.model_cache
        env.model_cache = {"GuardrailProbe": probe}
        try:
            env._validate_all_models()
        finally:
            env.model_cache = saved

    async def test_store_true_empty_deps_is_rejected(self):
        with self.assertRaises(ORMError) as ctx:
            self._validate_only(self._make_probe(store=True, deps=()))
        self.assertIn("declares no dependencies", str(ctx.exception))

    async def test_store_true_missing_decorator_is_rejected(self):
        with self.assertRaises(ORMError):
            self._validate_only(self._make_probe(store=True, deps=None))

    async def test_store_true_with_deps_is_allowed(self):
        # Declaring the dependency (even just the immutable id) satisfies the guardrail.
        self._validate_only(self._make_probe(store=True, deps=("id",)))

    async def test_store_false_empty_deps_is_allowed(self):
        # store=False recomputes on every read, so empty deps is fine there.
        self._validate_only(self._make_probe(store=False, deps=()))

    # --- @Model.calculate() dependency-PATH validation -----------------------------------
    # A non-stored compute's dependencies were previously never checked (they only feed
    # prefetch at read time), so a typo'd/dotted path silently stopped the field refreshing.
    # These lock in that every declared dependency path must resolve against the model graph.

    def _validate_two_models(self, parent, child):
        """Run _validate_all_models against a cache holding a parent + its to-many child."""
        env = env_ctx.get()
        saved = env.model_cache
        env.model_cache = {"ParentProbe": parent, "ChildProbe": child}
        try:
            env._validate_all_models()
        finally:
            env.model_cache = saved

    def _make_child(self):
        return type(
            "ChildProbe",
            (),
            {
                "_table_name": "child_probe",
                "_verbose_name": "Child Probe",
                "_is_through_table": False,
                "_fields": {"amount": Integer()},
            },
        )

    def _make_parent(self, *, deps):
        def _compute(self):  # pragma: no cover - never actually run
            pass

        _compute.calculate_dependencies = deps
        return type(
            "ParentProbe",
            (),
            {
                "_table_name": "parent_probe",
                "_verbose_name": "Parent Probe",
                "_is_through_table": False,
                "_fields": {
                    "qty": Integer(),
                    "lines": OneToMany("ChildProbe", related_name="parent"),
                    "total": Integer(calculate="_compute", store=False),
                },
                "_compute": _compute,
            },
        )

    async def test_bad_local_dep_path_is_rejected_even_when_not_stored(self):
        # The core gap this closes: a non-stored compute depending on a field that doesn't exist.
        with self.assertRaises(ORMError) as ctx:
            self._validate_only(self._make_probe(store=False, deps=("does_not_exist",)))
        self.assertIn("does not exist", str(ctx.exception))

    async def test_dotted_dep_path_is_rejected(self):
        # A dot instead of `__` (e.g. "tasks.progress") is a whole non-existent segment.
        with self.assertRaises(ORMError):
            self._validate_only(self._make_probe(store=False, deps=("some.field",)))

    async def test_id_dep_is_allowed(self):
        # "id" exists on every model but isn't a declared field — must be accepted.
        self._validate_only(self._make_probe(store=False, deps=("id",)))

    async def test_valid_to_many_dep_path_is_allowed(self):
        # calculate deps legitimately fan out through a to-many relation.
        self._validate_two_models(self._make_parent(deps=("lines__amount",)), self._make_child())

    async def test_bad_to_many_dep_path_is_rejected(self):
        with self.assertRaises(ORMError) as ctx:
            self._validate_two_models(self._make_parent(deps=("lines__amont",)), self._make_child())
        self.assertIn("does not exist", str(ctx.exception))
