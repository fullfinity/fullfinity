# SPDX-License-Identifier: Apache-2.0
"""Every country carries a seed-data handle (`country_fr`), so data files can name one.

Pins the generator (a fresh database's countries) and the `give_countries_identifiers`
migration that backfills an existing database's.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_country_identifiers
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.modules.core.migrations import give_countries_identifiers


class TestCountryIdentifiers(TestCase):
    async def test_generated_countries_carry_their_handle(self):
        Country = get_model("Country")
        france = await Country.filter(code="FRA").first()
        self.assertEqual(france.identifier, "country_fr")
        self.assertEqual(Country.identifier_for("GB"), "country_gb")
        unnamed = await Country.filter(identifier__isnull=True).count()
        self.assertEqual(unnamed, 0, "every generated country has an identifier")

    async def test_migration_replaces_the_stamp_an_existing_database_carries(self):
        """An existing database's countries were created without a handle, so `create`
        stamped each with a random `Country_<uuid>` — that, not NULL, is what the migration
        meets on a real upgrade."""
        Country = get_model("Country")
        germany = await Country.filter(code="DEU").first()
        austria = await Country.filter(code="AUT").first()
        await germany.update(identifier="Country_7f0c1d2e-0000-4000-8000-000000000001")
        await austria.update(identifier=None)

        await give_countries_identifiers(self.env)

        germany = await Country.filter(code="DEU").first()
        austria = await Country.filter(code="AUT").first()
        self.assertEqual(germany.identifier, "country_de")
        self.assertEqual(austria.identifier, "country_at")

    async def test_migration_leaves_a_foreign_code_and_a_chosen_handle_alone(self):
        Country = get_model("Country")
        custom = (await Country.create(name="Atlantis", code="ATL"))[0]
        stamped = custom.identifier
        spain = await Country.filter(code="ESP").first()
        await spain.update(identifier="my_spain")
        portugal = await Country.filter(code="PRT").first()
        await portugal.update(identifier="Country_7f0c1d2e-0000-4000-8000-000000000002")
        # A chosen handle that collides with Portugal's own: Portugal is skipped, not renamed over it.
        await custom.update(identifier="country_pt")

        await give_countries_identifiers(self.env)

        custom = await Country.filter(id=custom.id).first()
        spain = await Country.filter(code="ESP").first()
        portugal = await Country.filter(code="PRT").first()
        self.assertEqual(custom.identifier, "country_pt")
        self.assertEqual(spain.identifier, "my_spain")
        self.assertEqual(portugal.identifier, "Country_7f0c1d2e-0000-4000-8000-000000000002")
        self.assertTrue(stamped, "create stamps an identifier on a country given none")

    async def test_migration_leaves_a_stamped_foreign_code_alone(self):
        Country = get_model("Country")
        custom = (await Country.create(name="Atlantis", code="ATL"))[0]
        stamped = custom.identifier

        await give_countries_identifiers(self.env)

        custom = await Country.filter(id=custom.id).first()
        self.assertEqual(custom.identifier, stamped)
