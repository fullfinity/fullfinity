# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `link_kinds_of_unmanaged_integrations` data migration (integrations id 2).

Code finds providers by `provides` now. A module-backed integration gets its kinds from its
manifest through the registry, applied by the same upgrade; one no module backs (the demo sandbox gateway, a provider made
through the API) has no manifest, so the hook links its kind from the category it held —
before the category renames, since it reads "Messaging".

Run: ./fullfinity-server -c config.yaml test --module integrations -k provides_migration
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.integrations.migrations import link_kinds_of_unmanaged_integrations


class TestProvidesMigration(TestCase):
    async def _legacy(self, name, category):
        """An integration as an older database holds it: a category, no kinds — and possibly
        a category the Selection no longer lists, written past the ORM as replay finds it."""
        Integration = get_model("Integration")
        row = (await Integration.create(name=name, integration_category="Other"))[0]
        table = self.env.model_registry["Integration"]["_table_name"]
        await self.env.conn.execute(
            f'UPDATE "{table}" SET integration_category = $1 WHERE id = $2', category, row.id)
        return row.id

    async def _kinds(self, integration_id):
        row = await get_model("Integration").filter(id=integration_id).prefetch_related("provides").bypass_cache().first()
        return sorted(k.code for k in (row.provides or []))

    async def test_links_the_kind_each_old_category_meant(self):
        gateway = await self._legacy("Legacy Gateway", "Online Payment")
        sms = await self._legacy("Legacy SMS", "Messaging")
        rates = await self._legacy("Legacy Rates", "Banking")

        await link_kinds_of_unmanaged_integrations(self.env)

        self.assertEqual(await self._kinds(gateway), ["payments"])
        self.assertEqual(await self._kinds(sms), ["messaging"])
        # Banking never meant "bank feed" — exchange-rate sync was filed there too.
        self.assertEqual(await self._kinds(rates), [])

    async def test_a_module_backed_integration_is_left_to_its_manifest(self):
        module = await get_model("Module").filter(identifier="integrations").first()
        backed = await self._legacy("Legacy Backed", "Online Payment")
        await get_model("Integration").filter(id=backed).update(module=module.id)

        await link_kinds_of_unmanaged_integrations(self.env)

        self.assertEqual(await self._kinds(backed), [])

    async def test_running_it_again_changes_nothing(self):
        gateway = await self._legacy("Legacy Rerun", "Online Payment")
        await link_kinds_of_unmanaged_integrations(self.env)
        await link_kinds_of_unmanaged_integrations(self.env)
        self.assertEqual(await self._kinds(gateway), ["payments"])
        self.assertEqual(await get_model("IntegrationKind").filter(code="payments").count(), 1)

    async def test_a_manifest_backed_provider_is_linked_by_the_registry(self):
        """A module-backed provider's kinds come from its manifest, through the registry the
        upgrade applies after the schema sync — so payments, carriers and bank feeds are
        linked on the upgrade that introduces `provides`, not the next one."""
        stripe = await get_model("Integration").filter(identifier="payment_stripe").first()
        self.assertIsNotNone(stripe, "the registry lists every discovered integration module")
        await stripe.update(provides=[["clear"]])
        self.assertEqual(await self._kinds(stripe.id), [])

        await get_model("Module").sync_integration_registry()

        self.assertEqual(await self._kinds(stripe.id), ["payments"])
