# SPDX-License-Identifier: Apache-2.0
"""A relational setting's `default=` is a RESOLVER — evaluated on read, never stored.

A relational setting is an OVERRIDE: blank has to keep meaning "work it out at the point of
use". That used to make a default impossible. A callable one was discarded by `get_config`,
so the form could display an account every consumer read back as `None`; a constant one made
a deliberate clear unrepresentable, because clearing stores nothing and reads back as the
default again. The rule was therefore "relational settings must not declare a default", and
every consumption site hand-wrote `x or resolve_role(...)` for itself — a fallback that could
be forgotten silently, and was.

A resolver closes that: declared like any other default, evaluated by `get_config` on every
read, and deliberately NOT written onto the transient — which is what keeps the picker blank,
keeps clearing meaningful, and lets the form show what it currently resolves to as a
placeholder rather than a value.

These tests pin all four halves, because each fails silently on its own:
  * consumers see the resolved value (the original bug: form shows it, consumers get None);
  * nothing is stored, so the setting stays an override rather than a pinned snapshot;
  * an explicit choice still wins, and clearing goes back to resolving;
  * the form advertises the resolved value without turning it into a value.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class SettingResolverTest(TestCase):
    """`report_layout` is the reference resolver: blank resolves to the shipped layout."""

    async def _company_id(self):
        return get_model("Configuration")._config_company_id()

    async def _clear(self, company_id):
        await get_model("CompanyConfig").delete_value("report_layout", company_id)

    async def test_resolver_reaches_consumers(self):
        """The whole point: an unstored setting reads as the resolved record, not None."""
        Config = get_model("Configuration")
        company_id = await self._company_id()
        await self._clear(company_id)

        shipped = await get_model("ReportTemplate").filter(identifier="company_standard_layout").first()
        self.assertIsNotNone(shipped, "core ships company_standard_layout in data/")

        value = await Config.get_config("report_layout", company_id)
        self.assertEqual(
            value,
            shipped.id,
            "a blank relational setting must resolve for consumers — returning None is the "
            "bug that forced every consumption site to write its own fallback",
        )

    async def test_resolver_is_not_stored(self):
        """Resolving must not write. A stored value would pin the setting to a snapshot,
        so re-seeding or re-mapping the underlying record would stop reaching it."""
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        company_id = await self._company_id()
        await self._clear(company_id)

        await Config.get_config("report_layout", company_id)

        self.assertIsNone(
            await CompanyConfig.get_value("report_layout", company_id),
            "reading a resolver setting persisted it — blank must stay blank",
        )

    async def test_form_does_not_materialize_the_resolver(self):
        """The transient keeps the picker EMPTY. If the resolver were stamped on as a value
        it would look chosen, and `action_save` would have no way to tell the difference."""
        Config = get_model("Configuration")
        company_id = await self._company_id()
        await self._clear(company_id)

        config = await Config.new({})
        self.assertIsNone(
            config._comparable_value("report_layout"),
            "the settings form pre-filled a resolver setting — blank would stop being "
            "representable and the setting could never be cleared",
        )

    async def test_saving_an_untouched_form_stores_nothing(self):
        """Opening Settings and pressing Save must not silently pin every resolver."""
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        company_id = await self._company_id()
        await self._clear(company_id)

        config = await Config.new({"brand_color": "#123456"})
        await config.action_save()

        self.assertIsNone(
            await CompanyConfig.get_value("report_layout", company_id),
            "saving an unrelated setting pinned the resolver setting",
        )

    async def test_explicit_choice_wins_and_clearing_resolves_again(self):
        """An override is still an override — and reversible, which is the property a
        stored default would have destroyed."""
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        ReportTemplate = get_model("ReportTemplate")
        company_id = await self._company_id()

        shipped = await ReportTemplate.filter(identifier="company_standard_layout").first()
        other = await ReportTemplate.filter(id__neq=shipped.id).first()
        if other is None:
            self.skipTest("needs a second ReportTemplate to override with")

        await CompanyConfig.set_value("report_layout", other.id, company_id)
        self.assertEqual(
            await Config.get_config("report_layout", company_id),
            other.id,
            "an explicitly chosen value must beat the resolver",
        )

        await self._clear(company_id)
        self.assertEqual(
            await Config.get_config("report_layout", company_id),
            shipped.id,
            "clearing the picker must go back to resolving, not stay empty",
        )

    async def test_resolver_runs_for_the_company_being_asked_about(self):
        """`get_config(key, other_company_id)` must resolve for THAT company.

        Callers routinely ask about a company that is not the reader's own — posting reads
        `get_config(key, document.company.id)` — and a resolver reaches the company through
        the env. Without scoping the invocation, it would quietly resolve the reader's own
        accounts and post them to someone else's books, which no single-company test can see.
        """
        Config = get_model("Configuration")
        Company = get_model("Company")
        company_id = await self._company_id()
        other = await Company.filter(id__neq=company_id).first()
        if other is None:
            # Created rather than skipped: a skip here would silently retire the only check
            # that the resolver is company-correct, which is the half nothing else covers.
            other = (await Company.create(name="Resolver Test Co"))[0]

        seen = {}

        async def _spy(self):
            seen["company_id"] = get_model("Configuration")._config_company_id()
            return None

        field = Config._fields["report_layout"]
        original = field.default
        field.default = _spy
        try:
            await Config.get_config("report_layout", other.id)
        finally:
            field.default = original

        self.assertEqual(
            seen.get("company_id"),
            other.id,
            "the resolver ran for the reader's company instead of the one asked about",
        )

    async def test_form_shows_what_it_resolves_to(self):
        """The placeholder is the whole reason a blank picker doesn't read as 'mis-seeded'."""
        Config = get_model("Configuration")
        company_id = await self._company_id()
        await self._clear(company_id)

        shipped = await get_model("ReportTemplate").filter(identifier="company_standard_layout").first()
        display = await Config.resolved_setting_display("report_layout", company_id)
        self.assertEqual(
            display,
            shipped.display_name,
            "a blank resolver setting must advertise what it resolves to",
        )

    async def test_no_placeholder_when_a_value_is_stored(self):
        """A chosen value speaks for itself — a resolved placeholder underneath it would
        claim the setting resolves when it no longer does."""
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        company_id = await self._company_id()

        shipped = await get_model("ReportTemplate").filter(identifier="company_standard_layout").first()
        await CompanyConfig.set_value("report_layout", shipped.id, company_id)
        try:
            self.assertIsNone(
                await Config.resolved_setting_display("report_layout", company_id),
                "a stored setting must not also advertise a resolved placeholder",
            )
        finally:
            await self._clear(company_id)
