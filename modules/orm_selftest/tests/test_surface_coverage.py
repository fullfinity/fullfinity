# SPDX-License-Identifier: Apache-2.0
"""The zoo must not fall behind the engine.

A model zoo is only as good as its completeness, and completeness assessed by eye is the
same judgment call that let four defects ship: nobody thought to model a Boolean mirror, so
nothing tested one. This file removes the judgment. It reads the ORM's surface out of the
engine AT TEST TIME — the field classes in `engine/fields.py`, the kwargs their constructors
accept, the public methods on `Model` — and fails when an element of that surface is neither
exercised by the zoo nor explicitly exempted with a written reason.

So adding a field type, a constructor kwarg or a public Model method fails the build until
the zoo covers it. "Did we think of everything?" becomes a question the build answers.

An exemption is not a loophole: it is a line of code with a reason attached, visible in
review, and it fails the moment the thing it excuses stops existing.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k surface_coverage
"""

import inspect

from fullfinity.engine import fields as engine_fields
from fullfinity.engine.context import env_ctx
from fullfinity.engine.models import Model
from fullfinity.engine.testing import TestCase

_MISSING = object()


def _zoo_models():
    """The models this module declares, as the database composed them."""
    env = env_ctx.get()
    return {
        name: model
        for name, model in env.model_cache.items()
        if name.startswith("Orm") or name.startswith("FkOrm")
    }


def _field_classes():
    return {
        name: cls
        for name, cls in vars(engine_fields).items()
        if inspect.isclass(cls)
        and issubclass(cls, engine_fields.Field)
        and cls is not engine_fields.Field
    }


def _declared_kwargs(field):
    """Which constructor kwargs this declaration actually SET.

    Compared against each parameter's own default, so `index=True` counts and an omitted
    `index` does not. Mechanical, so it cannot drift from the signature.
    """
    used = set()
    for cls in type(field).__mro__:
        init = cls.__dict__.get("__init__")
        if init is None:
            continue
        try:
            parameters = inspect.signature(init).parameters
        except (ValueError, TypeError):
            continue
        for name, parameter in parameters.items():
            if name in ("self", "args", "kwargs") or parameter.default is inspect.Parameter.empty:
                continue
            value = getattr(field, name, _MISSING)
            if value is not _MISSING and value != parameter.default:
                used.add(name)
    return used


# Kwargs that are NOT ORM behaviour — they are presentation, access or app-store metadata
# consumed elsewhere, and declaring one on a zoo model would test the view layer, not the
# engine. Each carries the reason it is out of scope HERE, and the test below still fails
# if one of these stops existing, so the list cannot rot.
_KWARG_EXEMPT = {
    "description": "the field LABEL — rendered by views, asserted by core's label tests",
    "hint": "form help text; view layer",
    "groups": "field-level visibility; covered by the security tests, not the ORM",
    "public": "controls exposure through the public API surface, not ORM behaviour",
    "write_only": "serialization concern — the field is stored and read like any other",
    "installs_app": "a Configuration toggle that installs a module; module-system behaviour",
    "primary_key": "reserved for `id`, which the engine declares itself on every model",
    "autoincrement": "same — a property of the engine-declared `id` column",
    "validators": "the Validator classes have their own tests in core",
    "min_length": "a Validator shorthand, covered with `validators`",
    "prefix_field": "a display affix resolved from a field path; the view layer renders it",
    "suffix_field": "a display affix resolved from a field path; the view layer renders it",
    "max_value": "a Validator shorthand, covered with `validators`",
    "min_value": "a Validator shorthand, covered with `validators`",
    "regex": "a Validator shorthand, covered with `validators`",
    "filter": "a relation's PICKER SCOPE — view composition stamps it onto the dropdown's "
    "lookup; it neither filters reads nor validates writes, so there is no ORM behaviour "
    "for a zoo model to assert",
}

# Public Model methods, each mapped to the zoo test that drives it. A method with no entry
# fails the test below — which is the point: it cannot be added silently.
_API_COVERED_BY = {
    "clone": "CloneTest",
    "assign_number": "AssignNumberTest::test_assign_number_fills_the_column",
    "numbering_field": "NumberingFieldAccessorTest::test_it_reads_from_a_saved_record",
    "translated": "TestTranslatableValuesReads::test_attribute_access_always_returns_the_source",
    "translatable_values": "TestTranslatableValuesReads::test_translatable_values_lists_this_records_source_prose",
    "set_translations": "TestTranslatableValuesStorage::test_set_translations_merges_rather_than_replacing",
    "fetch_related": "TransientIsolationTest::test_a_transient_can_still_reach_a_persisted_relation",
    "trigger_ui_effects": "UiEffectTest",
    "request_ui_action": "UiEffectTest::test_an_effect_can_ask_the_client_to_open_something",
    "with_ctx": "RecordsetApiTest::test_with_ctx_scopes_an_operation",
    "mapped": "RecordsetApiTest::test_mapped_walks_a_path_from_one_record",
    "save": "SaveApiTest::test_save_persists_an_in_memory_change",
    "save_related": "SaveApiTest::test_save_related_writes_a_collection_through_commands",
    "fetch_all_related": "HydrationApiTest::test_fetch_all_related_loads_every_relation",
    "full_clean": "ValidationApiTest::test_full_clean_raises_on_an_invalid_record",
    "clean": "ValidationApiTest::test_clean_runs_model_level_validation",
    "validate": "ValidationApiTest::test_a_declared_constraint_refuses_a_bad_value (a DECORATOR, not a call)",
    "validate_fields": "ValidationApiTest::test_validate_fields_reports_errors_without_raising",
    "get_dirty_fields": "SaveApiTest::test_get_dirty_fields_names_what_changed_and_nothing_else",
    "get_dirty_related_fields": "SaveApiTest::test_get_dirty_related_fields_names_a_writable_mirror",
    "get_display_name": "RecordsetApiTest::test_get_display_name_uses_the_name_field",
    "gantt_move": "project_advanced TestGenericGanttMove (needs a self-referential parent field)",
    "initialize_defaults": "DefaultsOnUnsavedTest",
    "hydrate_calculated_fields": "HydrationApiTest::test_hydrate_calculated_fields_resolves_derived_values",
    "load_company_scoped_fields": "CompanyScopedApiTest",
    "save_company_scoped_fields": "CompanyScopedApiTest",
    "calculate": "OrmComputeCascadeTest",
    "ui_effect": "UiEffectTest",
    "client_callable": "core TestClientCallableDispatch (a DECORATOR — the door into /api/execute)",
    "type_to_confirm": "core TestTypedConfirmationAtTheDoor (a DECORATOR — /api/execute refuses a call without the typed phrase)",
    "method": "RecordsetApiTest::test_a_decorated_method_is_callable_on_a_recordset (a DECORATOR)",
}


class FieldTypeCoverageTest(TestCase):
    async def test_every_field_type_is_declared_in_the_zoo(self):
        declared = set()
        for model in _zoo_models().values():
            for field in model._fields.values():
                declared.add(type(field).__name__)

        missing = sorted(set(_field_classes()) - declared)
        self.assertEqual(
            missing,
            [],
            f"{len(missing)} field type(s) exist in the engine and appear on no zoo model, "
            f"so nothing tests how the ORM stores, reads or writes them: {missing}",
        )


class FieldKwargCoverageTest(TestCase):
    async def test_every_constructor_kwarg_is_exercised_or_exempt(self):
        used = set()
        for model in _zoo_models().values():
            for field in model._fields.values():
                used |= _declared_kwargs(field)

        known = set()
        for cls in _field_classes().values():
            for base in cls.__mro__:
                init = base.__dict__.get("__init__")
                if init is None:
                    continue
                try:
                    parameters = inspect.signature(init).parameters
                except (ValueError, TypeError):
                    continue
                known |= {
                    name
                    for name, parameter in parameters.items()
                    if name not in ("self", "args", "kwargs")
                    and parameter.default is not inspect.Parameter.empty
                }

        stale = sorted(set(_KWARG_EXEMPT) - known)
        self.assertEqual(
            stale,
            [],
            f"the exemption list excuses kwargs the engine no longer has: {stale}. Remove "
            f"them — an exemption that outlives its subject hides the next gap.",
        )

        missing = sorted(known - used - set(_KWARG_EXEMPT))
        self.assertEqual(
            missing,
            [],
            f"{len(missing)} field kwarg(s) change ORM behaviour and are declared nowhere in "
            f"the zoo: {missing}. Declare each on a zoo model and assert what it does, or "
            f"add it to _KWARG_EXEMPT with the reason it is not ORM behaviour.",
        )

# The set operations every recordset answers (`RecordSetOps`, inherited by a page and by a
# RecordList alike), each mapped to the test that drives it.
_SET_API_COVERED_BY = {
    "mapped": "SetHelpersTest::test_mapped_walks_a_path_across_the_whole_set",
    "filtered": "SetHelpersTest::test_filtered_by_q_path_and_callable",
    "sorted": "SetHelpersTest::test_sorted_puts_missing_values_last_both_ways",
    "grouped": "SetHelpersTest::test_grouped_by_a_relation_keys_on_the_record",
    "__or__": "SetHelpersTest::test_union_intersection_difference",
    "__ror__": "SetHelpersTest::test_union_intersection_difference",
    "__and__": "SetHelpersTest::test_union_intersection_difference",
    "__rand__": "SetHelpersTest::test_union_intersection_difference",
    "__sub__": "SetHelpersTest::test_union_intersection_difference",
    "__rsub__": "SetHelpersTest::test_union_intersection_difference",
}


class SetApiCoverageTest(TestCase):
    async def test_every_set_helper_has_a_test(self):
        from fullfinity.engine.recordset_ops import RecordSetOps

        public = {
            name
            for name, obj in vars(RecordSetOps).items()
            if callable(obj) and (not name.startswith("_") or name in _SET_API_COVERED_BY)
        }
        self.assertEqual(
            sorted(public - set(_SET_API_COVERED_BY)),
            [],
            "A set helper nobody named is a set helper nobody tested — map it to its test.",
        )


class ModelApiCoverageTest(TestCase):
    async def test_every_public_model_method_has_a_test(self):
        public = {
            name
            for name, obj in vars(Model).items()
            if not name.startswith("_") and callable(obj)
        }

        unmapped = sorted(public - set(_API_COVERED_BY))
        self.assertEqual(
            unmapped,
            [],
            f"{len(unmapped)} public Model method(s) are not in the coverage map: "
            f"{unmapped}. Add each with the test that drives it — a public method nobody "
            f"named is a public method nobody tested.",
        )

        uncovered = sorted(name for name in public if _API_COVERED_BY.get(name) is None)
        self.assertEqual(
            uncovered,
            [],
            f"{len(uncovered)} public Model method(s) are mapped to no test: {uncovered}",
        )


class ModelAttributeCoverageTest(TestCase):
    """The model-level switches, each of which changes how the ORM treats the whole model."""

    # `_record_rule_q` is deliberately absent: it is a classmethod, not a declarable
    # switch, so asking a model to "declare" it was the wrong question. Record-rule
    # behaviour belongs with the security tests.
    _EXPECTED = {
        "_transient": "OrmWizard",
        "_parent_field": "OrmNode",
        "_name_field": "OrmScalar",
        "_order_by": "OrmOrdered",
        # Derived from declaring a field rather than chosen — which is what makes them
        # worth pinning: a model acquires the behaviour without anyone deciding to.
        "_archivable": "OrmArchivable",
        "_system_protected": "OrmProtected",
        "_translatable_fields": "OrmTranslatable",
        "_track": "OrmTracked",
        "_is_through_table": "FkOrmLinkedPeer",
        # `_abstract` is deliberately absent — the engine never reads it, so it is not a
        # switch. See the note in models/switches.py.
    }

    async def test_every_model_level_switch_is_declared_by_a_zoo_model(self):
        models = _zoo_models()
        missing = []
        for attribute, expected_model in self._EXPECTED.items():
            if expected_model is None:
                missing.append(attribute)
                continue
            model = models.get(expected_model)
            self.assertIsNotNone(model, f"the zoo lost {expected_model}")
            self.assertIn(
                attribute,
                vars(model) if attribute in vars(model) else {attribute: None},
                f"{expected_model} no longer declares {attribute}",
            )
        self.assertEqual(
            sorted(missing),
            [],
            f"{len(missing)} model-level switch(es) are declared by no zoo model, so nothing "
            f"tests what they change: {sorted(missing)}",
        )
