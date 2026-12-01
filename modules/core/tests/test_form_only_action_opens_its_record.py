# SPDX-License-Identifier: Apache-2.0
"""A Form-only action with a single-record `global_filter` opens THAT record.

A window action with `modes: Form` has no list to pick from, so opening it can only mean one
record. The shell had no id to open — a settings link knows the action, not the row — so it
fell through to the create form: a provider setup link ("Google", "Microsoft 365" in the
Email section of Settings) landed on an empty **New** page offering to create a SECOND
Integration row, with every field on it hidden because the gates key on the record's own
identifier and a new record has none.

So the payload resolves the record when it is knowable: Form-only, a `global_filter`, and
exactly one match. Zero or many matches is not a singleton and stays a create form, which is
what a filter-less Form-only action (a genuine create action) means.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k FormOnlyActionOpensItsRecord
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import get_model


class TestFormOnlyActionOpensItsRecord(TestCase):
    async def _a_company_id(self):
        company = await get_model("Company").filter().order_by("id ASC").first()
        self.assertIsNotNone(company, "the test database seeds at least one company")
        return company.id

    async def test_a_single_match_resolves_to_that_record(self):
        from fullfinity.engine.action_builder import _resolve_singleton_record_id

        company_id = await self._a_company_id()
        resolved = await _resolve_singleton_record_id("Company", f"Q(id={company_id})")

        self.assertEqual(
            resolved,
            company_id,
            "a filter naming exactly one record must resolve to it — without this the "
            "settings link opens the create form for a record that already exists",
        )

    async def test_many_matches_are_not_a_singleton(self):
        from fullfinity.engine.action_builder import _resolve_singleton_record_id

        # Two records under one filter: not a singleton, so there is nothing to open.
        await get_model("Company").create([
            {"name": "Singleton Probe A"},
            {"name": "Singleton Probe B"},
        ])
        resolved = await _resolve_singleton_record_id("Company", "Q(name__startswith='Singleton Probe')")

        self.assertIsNone(resolved, "two matches is not one record — it must not pick either")

    async def test_no_match_resolves_to_nothing(self):
        from fullfinity.engine.action_builder import _resolve_singleton_record_id

        resolved = await _resolve_singleton_record_id("Company", "Q(name='No Such Company At All')")
        self.assertIsNone(resolved)

    async def test_an_unparseable_or_unknown_filter_never_breaks_the_screen(self):
        """The filter is module YAML, but a stale one must degrade to "no record", not a 500."""
        from fullfinity.engine.action_builder import _resolve_singleton_record_id

        self.assertIsNone(await _resolve_singleton_record_id("Company", "Q(no_such_field='x')"))
        self.assertIsNone(await _resolve_singleton_record_id("NoSuchModel", "Q(id=1)"))

    async def test_the_action_payload_carries_the_resolved_record(self):
        """End to end: the built payload names the record, which is what the shell opens."""
        from fullfinity.engine.action_builder import get_action

        company_id = await self._a_company_id()
        view = await get_model("UiView").filter(model="Company", type="Form").first()
        self.assertIsNotNone(view, "core ships a Company form view")

        registry_row = await get_model("ModelRegistry").filter(model="Company").first()
        action = (await get_model("WindowAction").create(
            name="Singleton Probe Action",
            identifier="singleton_probe_action",
            module="core",
            model=registry_row.id,
            modes="Form",
            global_filter=f"Q(id={company_id})",
            views=[["link", [view.id]]],
        ))[0]

        payload = await get_action(action_id=action.id)

        self.assertEqual(
            payload["record_id"],
            company_id,
            "a Form-only action whose filter names one record must hand the shell that "
            "record — otherwise it opens the create form instead",
        )
