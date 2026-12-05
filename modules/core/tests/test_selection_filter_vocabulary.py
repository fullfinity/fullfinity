# SPDX-License-Identifier: Apache-2.0
"""A filter comparing a Selection field with a value it can never hold is refused.

It used to match nothing (or, negated, everything) without a word: the daily reservation
sweep asked for transfer types whose move type was "Outbound" — a value of their direction —
and so never reserved a single customer delivery. What a field can hold is every choice any
module declares for it, so a choice another module contributes stays a fair thing to ask
for whether or not that module is installed here.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import ORMError
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase


class TestImpossibleSelectionValues(TestCase):
    async def test_a_value_the_field_cannot_hold_is_refused(self):
        Module = get_model("Module")
        for query in (
            Module.filter(state="Instaled"),
            Module.filter(state__in=["Installed", "Instaled"]),
            Module.filter(state__ne="Instaled"),
            Module.filter(state__nin=["Instaled"]),
            Module.filter(Q(state="Instaled") | Q(state="Installed")),
        ):
            with self.assertRaises(ORMError) as caught:
                await query.count()
            self.assertIn("Instaled", str(caught.exception))
            self.assertIn("Module.state", str(caught.exception))

    async def test_real_values_and_blank_still_filter(self):
        Module = get_model("Module")
        await Module.filter(state="Installed").count()
        await Module.filter(state__in=["Installed", "To Install"]).count()
        await Module.filter(state=None).count()
        await Module.filter(state="").count()
        # A search is not a claim about a value.
        await Module.filter(state__icontains="stal").count()

    async def test_a_choice_another_module_contributes_is_a_fair_question(self):
        # "Meeting" comes from the Meetings app's `_selection_add`, installed here or not.
        await get_model("ActivityType").filter(action_type="Meeting").count()
        with self.assertRaises(ORMError):
            await get_model("ActivityType").filter(action_type="Meetin").count()


class TestImpossibleSelectionValuesInStoredExpressions(TestCase):
    """A Q expression stored in a view or action — a `visible:` rule the browser judges, an
    action's filter — is checked when it is saved or gated, not only when it runs."""

    async def test_an_expression_naming_an_impossible_value_is_found(self):
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.selection_vocabulary import impossible_in_expression

        registry = env_ctx.get().model_registry

        def fields_of(name):
            entry = registry.get(name)
            return entry.get("fields", {}) if entry else None

        found = impossible_in_expression("Q(state='Instaled') | Q(state='Installed')", "Module", fields_of)
        self.assertEqual([(owner, field, bad) for _p, owner, field, bad, _k in found],
                         [("Module", "state", ["Instaled"])])
        self.assertEqual(impossible_in_expression("Q(state__in=['Installed', 'To Install'])", "Module", fields_of), [])
        self.assertEqual(impossible_in_expression("Q(action_type='Meeting')", "ActivityType", fields_of), [])

    async def test_a_field_not_declared_in_code_is_never_judged(self):
        """A Builder field's choices are edited in the database with no migration, so its old
        rows may hold a value it no longer offers — they must stay findable."""
        from fullfinity.engine.selection_vocabulary import vocabulary

        self.assertIsNone(vocabulary("NoSuchModel", "kind", ["Small"]))
        self.assertIsNotNone(vocabulary("Module", "state", None))

