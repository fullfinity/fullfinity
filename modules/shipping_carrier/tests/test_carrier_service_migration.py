# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `carrier_service` complex ledger entries (ShippingMethod + Transfer).

A service level used to be a free-text carrier code typed by hand; it is now a relation
to a synced `CarrierService` record. `carrier_service_codes_to_records` carries the typed
codes onto records and drops the old text column. This rebuilds that pre-migration shape
and proves the carry, the de-duplication, and the no-op on a database already migrated.

Run with:
    ./fullfinity-server -c config.yaml test --module shipping_carrier -k CarrierServiceMigration
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.shipping_carrier.migrations import (
    carrier_service_codes_to_records,
    sync_carrier_service_catalogs,
)


class TestCarrierServiceMigration(TestCase):
    async def _legacy_column(self, table):
        """Put back the text column the migration removes.

        Through `execute_ddl`, not the raw connection: DDL there strands prepared-statement
        plans and fails some unrelated test later (pinned by core's no-raw-DDL test)."""
        await self.execute_ddl(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS carrier_service varchar(64)")

    async def _carrier(self, name):
        Integration = get_model("Integration")
        integ = await Integration.create(name=name, integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))
        return await Integration.filter(id=integ.id).prefetch_related("module").first()

    async def _method(self, name, product):
        ShippingMethod = get_model("ShippingMethod")
        return await ShippingMethod.create(
            name=name, delivery_type="Live Carrier Rate", product=product.id
        )

    async def test_typed_codes_become_records(self):
        Product = get_model("Product")
        CarrierService = get_model("CarrierService")
        ShippingMethod = get_model("ShippingMethod")
        table = ShippingMethod._table_name

        product = await Product.create(name="Migration Shipping Product")
        carrier = await self._carrier("Migration Carrier")
        express = await self._method("Migration Express", product)
        economy = await self._method("Migration Economy", product)
        # A second method on the SAME code must land on the same record, not a duplicate.
        also_express = await self._method("Migration Express Two", product)

        await self._legacy_column(table)
        for method, code in ((express, "P"), (economy, "N"), (also_express, "P")):
            await self.env.conn.execute(
                f"UPDATE {table} SET carrier_service = $1, shipping_integration_id = $2 WHERE id = $3",
                code, carrier.id, method.id,
            )

        await carrier_service_codes_to_records(self.env)

        services = await CarrierService.filter(integration=carrier.id).all()
        self.assertEqual(sorted(s.code for s in services), ["N", "P"])

        express = await ShippingMethod.filter(id=express.id).prefetch_related("carrier_service").first()
        also = await ShippingMethod.filter(id=also_express.id).prefetch_related("carrier_service").first()
        economy = await ShippingMethod.filter(id=economy.id).prefetch_related("carrier_service").first()
        self.assertEqual(express.carrier_service.code, "P")
        self.assertEqual(also.carrier_service_id, express.carrier_service_id)
        self.assertEqual(economy.carrier_service.code, "N")

        # The text column is gone, so a re-run has nothing to do and must not fail.
        await carrier_service_codes_to_records(self.env)

    async def test_code_without_a_carrier_is_left_blank(self):
        """Nothing to key the code to — the row keeps "cheapest quoted" rather than
        inventing a carrier for it."""
        Product = get_model("Product")
        ShippingMethod = get_model("ShippingMethod")
        table = ShippingMethod._table_name

        product = await Product.create(name="Orphan Shipping Product")
        method = await self._method("Orphan Method", product)

        await self._legacy_column(table)
        await self.env.conn.execute(
            f"UPDATE {table} SET carrier_service = 'P', shipping_integration_id = NULL WHERE id = $1",
            method.id,
        )

        await carrier_service_codes_to_records(self.env)

        method = await ShippingMethod.filter(id=method.id).first()
        self.assertIsNone(method.carrier_service_id)

    async def test_fresh_database_is_a_no_op(self):
        """No text column (a database created after the change) — nothing happens."""
        await carrier_service_codes_to_records(self.env)


class TestCatalogBackfill(TestCase):
    """Syncing runs on enable, which never fires for a carrier that was already enabled —
    so the upgrade fills those catalogs, or the picker is empty with no hint why."""

    async def test_an_integration_with_no_provider_is_skipped(self):
        """`supports_shipping()` is False with no provider module, so there is nothing to
        ask for services — and asking anyway would raise."""
        Integration = get_model("Integration")
        CarrierService = get_model("CarrierService")
        integ = await Integration.create(name="Backfill Bare", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))

        await sync_carrier_service_catalogs(self.env)

        self.assertEqual(await CarrierService.filter(integration=integ.id).count(), 0)

    async def test_an_already_enabled_carrier_gets_its_catalog(self):
        Integration = get_model("Integration")
        CarrierService = get_model("CarrierService")
        integ = await Integration.create(name="Backfill Carrier", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))
        await integ.update(enabled=True)

        composed = type(await Integration.filter(id=integ.id).prefetch_related("module").first())
        supports, services = composed.supports_shipping, composed.carrier_services

        async def _supports(self):
            return True

        async def _services(self):
            return [{"code": "P", "name": "Express Worldwide"}]

        composed.supports_shipping, composed.carrier_services = _supports, _services
        try:
            await sync_carrier_service_catalogs(self.env)
        finally:
            composed.supports_shipping, composed.carrier_services = supports, services

        stocked = await CarrierService.filter(integration=integ.id).all()
        self.assertEqual([(s.code, s.name) for s in stocked], [("P", "Express Worldwide")])
