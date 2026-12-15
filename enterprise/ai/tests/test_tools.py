# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The tool surface: what the assistant can reach, and what it is refused.

The tests that matter here are the refusals. Model output is untrusted — a field name is
a guess until it is checked — and the failure this guards against is not a crash but a
confident answer computed over the wrong column, which looks exactly like a right one.

Run with:
    ./fullfinity-server -c config.yaml test --module ai -k tools
"""

from unittest import mock

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase

from fullfinity.engine.assistant.tools import (
    _with_currencies,
    compose_view,
    find_capability,
    get_model_schema,
    get_record,
    list_models,
    query_records,
)


class TestDiscovery(TestCase):
    async def test_models_are_listed_with_their_labels(self):
        models = await list_models()
        names = {entry["model"] for entry in models}
        self.assertIn("Contact", names)

    async def test_join_tables_and_wizards_are_not_offered(self):
        """Plumbing has no independent meaning; offering it invites nonsense questions."""
        names = {entry["model"] for entry in await list_models()}
        self.assertFalse({n for n in names if n.startswith("Fk")})

    async def test_schema_reports_types_and_labels(self):
        schema = await get_model_schema("Contact")
        self.assertEqual(schema["model"], "Contact")
        self.assertIn("name", schema["fields"])
        self.assertIn("label", schema["fields"]["name"])

    async def test_schema_reports_what_a_write_needs_and_may_not_touch(self):
        """Without `required` an assistant learns it by a refused create; without `readonly`
        it never learns at all — the write API strips the field and the value is not applied."""
        from fullfinity.engine.api.api import _strip_uneditable_fields

        fields = (await get_model_schema("Contact"))["fields"]
        self.assertTrue(fields["name"].get("required"))
        self.assertNotIn("required", fields["email"])

        # `readonly` is exactly what a create drops — one answer, on every field.
        kept = {name: None for name in fields}
        _strip_uneditable_fields(get_model("Contact"), kept, operation="create")
        dropped = set(fields) - set(kept)
        self.assertTrue(dropped, "Contact has fields a write cannot set")
        self.assertEqual(
            {name for name, entry in fields.items() if entry.get("readonly")}, dropped,
        )

    async def test_a_filter_on_a_value_no_choice_offers_is_refused_with_the_real_values(self):
        """`state='failed'` can never match: no module declares it and no migration converts
        it. It is refused, naming the values the field holds, so an assistant retries with
        the real word instead of reading 0 as fact."""
        from fullfinity.engine.assistant.tools import query_records
        from fullfinity.engine.exceptions import ORMError

        with self.assertRaises(ORMError) as caught:
            await query_records("AiExtraction", "Q(state='failed')")
        self.assertIn("Failed", str(caught.exception), "the refusal carries the real values")
        with self.assertRaises(ORMError) as caught:
            await query_records("AiExtraction", "Q(state__in=['Failed', 'extracted'])")
        self.assertIn("'extracted'", str(caught.exception))

        self.assertNotIn("notes", await query_records("AiExtraction", "Q(state='Failed')"))
        self.assertNotIn(
            "notes", await query_records("AiExtraction", "Q(state__icontains='fail')"),
            "a pattern is not a claim that a value exists",
        )

    async def test_schema_reports_a_selection_s_choices(self):
        """The choices are the vocabulary — without them a filter is guesswork."""
        schema = await get_model_schema("AiExtraction")
        self.assertEqual(set(schema["fields"]["state"]["choices"]), {"Extracted", "Failed"})

    async def test_an_unknown_model_is_a_readable_refusal(self):
        with self.assertRaises(UserError):
            await get_model_schema("NoSuchModel")


class TestQuerying(TestCase):
    async def setUp(self):
        Contact = get_model("Contact")
        self.vendor = (await Contact.create(name="Acme Corp Ltd", is_vendor=True))[0]
        await Contact.create(name="Zeta Retail", is_customer=True)

    async def test_records_come_back_filtered(self):
        result = await query_records(
            "Contact", filter="Q(name='Acme Corp Ltd')", fields=["name"]
        )
        self.assertEqual([row["name"] for row in result["records"]], ["Acme Corp Ltd"])

    async def test_the_filter_actually_narrows(self):
        """A filter that quietly matched everything would look identical in the output."""
        result = await query_records(
            "Contact", filter="Q(name='Zeta Retail') & Q(is_vendor=True)", fields=["name"]
        )
        self.assertEqual(result["count"], 0)

    async def test_an_unknown_field_is_refused_before_querying(self):
        with self.assertRaises(UserError):
            await query_records("Contact", fields=["not_a_field"])

    async def test_a_broken_filter_is_a_readable_refusal(self):
        """The model wrote the filter, so it needs an error it can correct."""
        with self.assertRaises(UserError):
            await query_records("Contact", filter="Q(is_vendor=")

    async def test_a_filter_cannot_reach_builtins(self):
        """The eval globals are the query API's own — no builtins, no imports."""
        with self.assertRaises(UserError):
            await query_records("Contact", filter="__import__('os').listdir('.')")

    async def test_row_count_is_capped(self):
        """An answer is a view, not fifty rows pasted into the context."""
        Contact = get_model("Contact")
        for i in range(60):
            await Contact.create(name=f"Bulk {i}")
        result = await query_records("Contact", limit=500)
        self.assertLessEqual(result["count"], 50)

    async def test_a_single_record_reads_back(self):
        record = await get_record("Contact", self.vendor.id, fields=["name"])
        self.assertEqual(record["name"], "Acme Corp Ltd")

    async def test_a_missing_record_is_a_readable_refusal(self):
        with self.assertRaises(UserError):
            await get_record("Contact", 999999)


class TestComposeView(TestCase):
    async def test_a_list_spec_comes_back_as_a_descriptor(self):
        """A descriptor, not data — the view is populated by the same path the UI uses."""
        spec = await compose_view("Contact", "List", filter="Q(is_vendor=True)")
        self.assertEqual(spec["type"], "view_spec")
        self.assertEqual(spec["view_type"], "List")
        self.assertEqual(spec["filter"], "Q(is_vendor=True)")

    async def test_a_pivot_spec_is_validated_against_the_model(self):
        spec = await compose_view(
            "Contact", "Pivot", row_fields=["country"], measures=["Count"]
        )
        self.assertEqual(spec["spec"]["row_fields"], ["country"])

    async def test_a_pivot_over_an_unknown_field_is_refused(self):
        with self.assertRaises(UserError):
            await compose_view("Contact", "Pivot", row_fields=["not_a_field"], measures=["Count"])

    async def test_a_pivot_over_free_text_is_refused(self):
        """Grouping by a name gives one row per record, which is not a summary."""
        with self.assertRaises(UserError):
            await compose_view("Contact", "Pivot", row_fields=["name"], measures=["Count"])

    async def test_an_unrenderable_view_type_is_refused(self):
        with self.assertRaises(UserError):
            await compose_view("Contact", "Gantt")


class TestMoneyAndComputedFields(TestCase):
    """Two things the tools have to say out loud, because getting them wrong is silent.

    An amount without its currency is a number the assistant states as if the reader knows
    the unit — and two records of one model can be in different currencies, so there is no
    house currency to fall back on. A computed field has no column, so filtering or sorting
    by one fails the whole query rather than the field.
    """

    async def test_a_computed_field_is_marked_unfilterable(self):
        schema = await get_model_schema("Attachment")
        # `url` is worked out when the record is read; there is no column behind it.
        self.assertFalse(schema["fields"]["url"]["filterable"])

    async def test_a_stored_field_carries_no_such_warning(self):
        """The marker has to mean something — on everything it would mean nothing."""
        schema = await get_model_schema("Attachment")
        self.assertNotIn("filterable", schema["fields"]["name"])

    async def test_asking_for_an_amount_brings_its_currency_along(self):
        """The assistant asks for the total; reading it alone is what loses the unit."""
        registry = {
            "name": {"type": "Char"},
            "total": {"type": "Monetary", "currency_field": "currency"},
            "currency": {"type": "ManyToOne", "related_model": "Currency"},
        }
        self.assertEqual(
            _with_currencies(registry, ["name", "total"]), ["name", "total", "currency"]
        )

    async def test_the_currency_is_added_once_however_many_amounts_ask_for_it(self):
        registry = {
            "total": {"type": "Monetary", "currency_field": "currency"},
            "tax": {"type": "Monetary", "currency_field": "currency"},
            "currency": {"type": "ManyToOne", "related_model": "Currency"},
        }
        self.assertEqual(_with_currencies(registry, ["total", "tax"]), ["total", "tax", "currency"])

    async def test_asking_for_everything_is_left_alone(self):
        """An empty field list already means every field, currency included — turning it
        into a list would narrow the answer to just the amounts."""
        registry = {"total": {"type": "Monetary", "currency_field": "currency"}}
        self.assertEqual(_with_currencies(registry, []), [])


class TestDateGrouping(TestCase):
    """"By month" is a grouping the pivot has always supported. Until the tool could say
    so, the assistant's only honest move was to total the months by hand and type the table
    into a 380px panel — which is neither sortable nor drillable nor right for long."""

    async def test_a_date_dimension_can_name_its_period(self):
        spec = await compose_view(
            "Contact", "Pivot",
            row_fields=[{"field": "created_date", "interval": "month"}],
            measures=["Count"],
        )
        self.assertEqual(spec["spec"]["row_fields"][0]["interval"], "month")

    async def test_an_unknown_period_is_refused_with_the_real_ones(self):
        with self.assertRaises(UserError) as caught:
            await compose_view(
                "Contact", "Pivot",
                row_fields=[{"field": "created_date", "interval": "fortnight"}],
            )
        self.assertIn("month", str(caught.exception))

    async def test_a_period_on_something_that_is_not_a_date_is_refused(self):
        """Silently ignoring it would produce a pivot grouped by the wrong thing, which
        reads exactly like one grouped by the right thing."""
        with self.assertRaises(UserError):
            await compose_view(
                "Contact", "Pivot",
                # Groupable, so it gets past that check and reaches the date one.
                row_fields=[{"field": "is_customer", "interval": "month"}],
            )


class TestFindingCapability(TestCase):
    """"How do I record landed costs" is not a question about records.

    The model registry only holds what this database installed, so a capability the product
    ships reads as one it does not have — and the assistant spends every turn it has hunting
    for a model that was never going to be there.
    """

    async def test_an_app_this_database_has_not_installed_is_still_findable(self):
        Module = get_model("Module")
        await Module.create(
            name="Landed Costs", identifier="landed_cost_probe",
            description="Spread freight, duty and insurance across the goods received.",
            state="Not Installed", icon="Ship",
            category=(await get_model("ModuleCategory").filter().first()).id,
        )
        found = await find_capability("landed costs")
        apps = {entry["app"]: entry for entry in found["apps"]}
        self.assertIn("Landed Costs", apps)
        self.assertFalse(apps["Landed Costs"]["installed"])

    async def test_what_is_already_installed_comes_first(self):
        """What they have is the answer more often than what they could add."""
        found = await find_capability("invoice")
        installed = [entry["installed"] for entry in found["apps"]]
        self.assertEqual(installed, sorted(installed, reverse=True))

    async def test_settings_are_searched_too(self):
        """A feature that exists but is switched off is the other half of "how do I"."""
        found = await find_capability("company")
        self.assertTrue(found["settings"])

    async def test_a_topic_of_only_short_words_asks_for_nothing(self):
        """Searching on "a" and "is" would match every app there is."""
        self.assertEqual(await find_capability("is a of"), {"apps": [], "settings": []})


class TestSettingValues(TestCase):
    """A setting's value is often the answer to "why isn't this happening" — read as the
    person asking, under the settings form's own gate, never elevated past it."""

    def _setting(self, found, label):
        return next(entry for entry in found["settings"] if entry["setting"] == label)

    async def test_a_global_setting_comes_with_its_value(self):
        found = await find_capability("session timeout")
        entry = self._setting(found, "Session Timeout (minutes)")
        self.assertEqual(entry["value"], 480)
        self.assertNotIn("for_company", entry)

    async def test_a_company_scoped_setting_is_read_for_the_company_and_says_which(self):
        async with self.act_as_role("core_internal"):
            env = env_ctx.get()
            company_id = env.company_id
            name = {c["id"]: c["name"] for c in env.allowed_companies}[company_id]
        await get_model("CompanyConfig").set_value("brand_color", "#123456", company_id)
        async with self.act_as_role("core_internal"):
            entry = self._setting(await find_capability("brand color", company_id=company_id), "Brand Color")
        self.assertEqual(entry["value"], "#123456")
        self.assertEqual(entry["for_company"], name)

    async def test_a_company_the_person_cannot_access_is_refused_not_swapped(self):
        with self.assertRaises(UserError):
            await find_capability("brand color", company_id=987654321)

    async def test_a_relational_setting_is_named_not_numbered(self):
        """Unset, the layout setting resolves — and what is reported is what the system uses."""
        entry = self._setting(await find_capability("report layout"), "Report Layout")
        layout = await get_model("ReportTemplate").filter(identifier="company_standard_layout").first()
        self.assertEqual(entry["value"], layout.display_name)

    async def test_a_setting_outside_the_person_s_groups_is_named_never_valued(self):
        field = get_model("Configuration")._fields["session_timeout"]
        with mock.patch.object(field, "groups", ("core_admin",)):
            async with self.act_as_role("core_internal"):
                entry = self._setting(await find_capability("session timeout"), "Session Timeout (minutes)")
        self.assertNotIn("value", entry)
        self.assertIn("value_hidden", entry)
        self.assertNotIn("480", entry["value_hidden"])

    async def test_a_secret_is_never_read(self):
        field = get_model("Configuration")._fields["session_timeout"]
        with mock.patch.object(field, "masked", True):
            entry = self._setting(await find_capability("session timeout"), "Session Timeout (minutes)")
        self.assertEqual(set(entry), {"setting", "about", "value_hidden"})


class TestOpeningOneRecord(TestCase):
    """"Take me to their record" opened the blank create form.

    A Form is one record, and a spec that could not say which one resolved to the model's
    default form — an empty one — which reads as the assistant having lost the record it
    had just spent three paragraphs describing.
    """

    async def test_a_form_carries_the_record_to_open(self):
        contact = (await get_model("Contact").create(name="Northwind Traders"))[0]
        spec = await compose_view("Contact", "Form", record_id=contact.id)
        self.assertEqual(spec["record_id"], contact.id)

    async def test_a_form_without_one_is_refused(self):
        with self.assertRaises(UserError):
            await compose_view("Contact", "Form")

    async def test_a_list_cannot_carry_one(self):
        """A record id on a list is a category error, and silently ignoring it would open
        the list when someone asked for the record."""
        with self.assertRaises(UserError):
            await compose_view("Contact", "List", record_id=1)


class TestModelsWithNoMenu(TestCase):
    """A model with no WindowAction still opens.

    Valuation layers, ledger internals and link rows have no menu and no stored action —
    they are still readable records with real fields, and "show me the cost layers behind
    that" is a fair thing to ask. The engine builds the views for them; it just used to
    label the result a client action, which told the shell to render a JS component whose
    name was null and took the whole page down.
    """

    async def _screenless(self):
        Registry = get_model("ModelRegistry")
        WindowAction = get_model("WindowAction")
        for candidate in await Registry.filter(is_through_table=False, is_transient=False).all():
            if not await WindowAction.filter(model__model=candidate.model).first():
                return candidate.model
        return None

    async def test_it_composes_a_view_like_any_other(self):
        model = await self._screenless()
        if not model:
            self.skipTest("every model in this database has an action")
        spec = await compose_view(model, "List")
        self.assertEqual(spec["view_type"], "List")

    async def test_the_action_is_a_window_action_not_a_client_one(self):
        """The one that mattered: a null client-action name white-screens the app."""
        from fullfinity.engine.action_builder import get_action

        model = await self._screenless()
        if not model:
            self.skipTest("every model in this database has an action")
        action = await get_action(model=model)
        self.assertTrue(action["views"])
        self.assertEqual(action["type"], "window_action")
        self.assertIsNone(action["client_action"])


class TestActionPayloadCollections(TestCase):
    """A collection in an action payload is empty or full — never absent.

    Saved filters are only loaded for a stored action, so a model resolved without one sent
    null. The client sets that straight into state three components read `.length` off, and
    the page went white on the next render — for a model whose only sin was having no menu.
    """

    async def _screenless(self):
        Registry = get_model("ModelRegistry")
        WindowAction = get_model("WindowAction")
        for candidate in await Registry.filter(is_through_table=False, is_transient=False).all():
            if not await WindowAction.filter(model__model=candidate.model).first():
                return candidate.model
        return None

    async def test_saved_filters_come_back_as_a_list_with_no_stored_action(self):
        from fullfinity.engine.action_builder import get_action

        model = await self._screenless()
        if not model:
            self.skipTest("every model in this database has an action")
        action = await get_action(model=model)
        self.assertEqual(action["user_filters"], [])

    async def test_and_still_do_for_an_ordinary_action(self):
        from fullfinity.engine.action_builder import get_action

        action = await get_action(model="Contact")
        self.assertIsInstance(action["user_filters"], list)
