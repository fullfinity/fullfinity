# SPDX-License-Identifier: Apache-2.0
"""Activity types and country groups are reference data a company maintains itself.

Both used to exist only as shipped rows (activity types) or not at all (country groups —
tax rules and price lists pick them, nothing created them). Pins that each has a setup
screen reached from the General tab's Setup panel, that admins maintain them while
internal users only read them, and that code scheduling a shipped activity type finds it
by identifier — so a company renaming "Call" to "Phone Call" changes nothing for it.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k activity_type_country_group
"""

from fullfinity.engine.base import *
from fullfinity.engine.testing import TestCase


def _links(tree):
    """Every settingsLink action anywhere in an arch (plain or an inheriting view's operations)."""
    if isinstance(tree, dict):
        if tree.get("type") == "settingsLink":
            yield tree.get("properties", {}).get("action")
        for value in tree.values():
            yield from _links(value)
    elif isinstance(tree, list):
        for item in tree:
            yield from _links(item)


def _find_anchor(nodes, anchor):
    for node in nodes or []:
        if node.get("anchor") == anchor:
            return node
        found = _find_anchor(node.get("content"), anchor)
        if found:
            return found
    return None


class TestActivityTypeCountryGroupSetup(TestCase):
    async def test_setup_panel_links_both_screens(self):
        UiView = get_model("UiView")
        view = await UiView.filter(identifier="configuration_form_view").get()
        arch = view.arch if isinstance(view.arch, list) else view.arch.get("content", [])
        setup = _find_anchor(arch, "general_setup")
        self.assertIsNotNone(setup, "the General tab's Setup panel is missing")
        actions = set(_links([setup]))
        self.assertIn("activity_type_action", actions)
        self.assertIn("contact_category_action", actions)
        self.assertIn("industry_action", actions)

    async def test_actions_open_their_list_and_form(self):
        WindowAction = get_model("WindowAction")
        for identifier, views in (
            ("country_group_action", {"country_group_list_view", "country_group_form_view"}),
            ("activity_type_action", {"activity_type_list_view", "activity_type_form_view"}),
            ("contact_category_action", {"contact_category_list_view"}),
            ("industry_action", {"industry_list_view"}),
        ):
            action = await WindowAction.filter(identifier=identifier).get()
            await action.fetch_related("views")
            self.assertEqual({v.identifier for v in action.views}, views, identifier)

    async def test_admin_maintains_internal_user_reads(self):
        Country = get_model("Country")
        CountryGroup = get_model("CountryGroup")
        ActivityType = get_model("ActivityType")
        countries = await Country.filter().order_by("id ASC").limit(2).all()
        self.assertEqual(len(countries), 2)

        async with self.act_as_role("core_internal", "core_admin"):
            group = await CountryGroup.create(
                name="Probe Region", countries=[["link", [c.id for c in countries]]]
            )
            site_visit = await ActivityType.create(name="Site Visit", icon="MapPin", default_scheduled_date=3)

        await group.fetch_related("countries")
        self.assertEqual({c.id for c in group.countries}, {c.id for c in countries})

        async with self.act_as_role("core_internal"):
            self.assertIsNotNone(await CountryGroup.filter(id=group.id).first())
            self.assertIsNotNone(await ActivityType.filter(id=site_visit.id).first())
            with self.assertRaises(AccessError):
                await CountryGroup.create(name="Not Allowed")
            with self.assertRaises(AccessError):
                await ActivityType.create(name="Not Allowed")

    async def test_shipped_type_resolves_by_identifier_after_rename(self):
        ActivityType = get_model("ActivityType")
        call = await ActivityType.filter(identifier="activity_call").get()
        await call.update(name="Phone Call")
        resolved = await ActivityType.resolve_shipped("activity_call")
        self.assertEqual(resolved.id, call.id)
        self.assertEqual(await ActivityType.filter(name="Call").count(), 0, "no duplicate minted")

    async def test_missing_shipped_type_falls_back_to_to_do(self):
        ActivityType = get_model("ActivityType")
        to_do = await ActivityType.filter(identifier="activity_to_do").get()
        resolved = await ActivityType.resolve_shipped("some_module_type_that_was_deleted")
        self.assertEqual(resolved.id, to_do.id)

    async def test_standard_type_cannot_be_deleted(self):
        ActivityType = get_model("ActivityType")
        call = await ActivityType.filter(identifier="activity_call").get()
        with self.assertRaises(UserError):
            await call.delete()

    async def test_tag_lists_are_edited_in_place(self):
        UiView = get_model("UiView")
        for identifier in ("contact_category_list_view", "industry_list_view"):
            view = await UiView.filter(identifier=identifier).get()
            self.assertTrue(view.arch[0].get("editable"), identifier)

    async def test_deleting_a_contact_category_or_industry_in_use_detaches_it(self):
        Contact = get_model("Contact")
        ContactCategory = get_model("ContactCategory")
        Industry = get_model("Industry")
        vip = await ContactCategory.create(name="Probe VIP", color="#FFCBD3")
        retail = await Industry.create(name="Probe Retail")
        contact = await Contact.create(
            name="Probe Contact", categories=[["link", [vip.id]]], industry=retail.id
        )
        await vip.delete()
        await retail.delete()
        fresh = await Contact.filter(id=contact.id).get()
        await fresh.fetch_related("categories")
        self.assertEqual(list(fresh.categories), [])
        self.assertIsNone(fresh.industry_id)

    async def test_common_country_groups_ship_with_their_members(self):
        from fullfinity.modules.core.country_groups import SEEDED_COUNTRY_GROUPS

        CountryGroup = get_model("CountryGroup")
        for identifier, codes in SEEDED_COUNTRY_GROUPS.items():
            group = await CountryGroup.filter(identifier=identifier).get()
            await group.fetch_related("countries")
            self.assertEqual(sorted(c.code for c in group.countries), sorted(codes), identifier)
        eu = await CountryGroup.filter(identifier="country_group_eu").get()
        await eu.fetch_related("countries")
        self.assertEqual(len(eu.countries), 27)

    async def test_filling_seeded_groups_keeps_a_company_edit(self):
        from fullfinity.modules.core.country_groups import fill_seeded_country_groups

        CountryGroup = get_model("CountryGroup")
        gcc = await CountryGroup.filter(identifier="country_group_gcc").get()
        await gcc.fetch_related("countries")
        keep = gcc.countries[0].id
        await gcc.update(countries=[["set", [keep]]])
        await fill_seeded_country_groups()
        fresh = await CountryGroup.filter(id=gcc.id).get()
        await fresh.fetch_related("countries")
        self.assertEqual([c.id for c in fresh.countries], [keep])


class TestArchivingActivityTypes(TestCase):
    async def test_a_custom_type_can_be_archived(self):
        ActivityType = get_model("ActivityType")
        site_visit = await ActivityType.create(name="Site Visit")
        await site_visit.update(active=False)
        self.assertIsNone(await ActivityType.filter(id=site_visit.id).first(), "archived types leave the pickers")

    async def test_a_standard_type_cannot_be_archived(self):
        to_do = await get_model("ActivityType").filter(identifier="activity_to_do").first()
        with self.assertRaises(UserError):
            await to_do.update(active=False)


class TestEuroForCroatiaAndBulgaria(TestCase):
    """Core ledger entry 46."""

    async def test_retired_currencies_move_to_euro_and_a_choice_stands(self):
        from fullfinity.modules.core.migrations import euro_for_croatia_and_bulgaria

        conn = type(self).env.conn
        eur = await conn.fetchval("SELECT id FROM currency WHERE name = 'EUR'")
        usd = await conn.fetchval("SELECT id FROM currency WHERE name = 'USD'")
        hrk = await conn.fetchval(
            "INSERT INTO currency (name, created_date, updated_date) VALUES ('HRK', now(), now()) RETURNING id"
        ) if not await conn.fetchval("SELECT id FROM currency WHERE name = 'HRK'") else \
            await conn.fetchval("SELECT id FROM currency WHERE name = 'HRK'")
        await conn.execute("UPDATE country SET currency_id = $1 WHERE code = 'HRV'", hrk)
        await conn.execute("UPDATE country SET currency_id = $1 WHERE code = 'BGR'", usd)

        await euro_for_croatia_and_bulgaria(type(self).env)

        self.assertEqual(await conn.fetchval("SELECT currency_id FROM country WHERE code = 'HRV'"), eur)
        self.assertEqual(await conn.fetchval("SELECT currency_id FROM country WHERE code = 'BGR'"), usd)
