# SPDX-License-Identifier: Apache-2.0
"""Carrier-shipping data migrations — hooks referenced by this module's schema-change
ledger (schema_changes.yaml). Each hook takes ``env`` and is a no-op where it doesn't
apply, so it replays safely once per DB via the id clock."""

import logging

from fullfinity.engine.base import get_model
from fullfinity.engine.db import quote_identifier

logger = logging.getLogger(__name__)

# Both models named the service the same way, and both move the same way.
_SERVICE_COLUMNS = (
    ("ShippingMethod", "shipping_integration_id"),
    ("Transfer", "shipping_integration_id"),
)


async def sync_carrier_service_catalogs(env):
    """Stock the service catalog for carriers that were already set up.

    Syncing runs when an integration is enabled — which does nothing for an
    integration enabled *before* services became records. Those installs would upgrade
    into an empty picker on every shipping method, with the only way out being a button
    the user has no reason to suspect they need. So fill the catalog once here.

    Idempotent: `sync_for` matches on (integration, code), so re-running renames in place
    rather than duplicating.
    """
    Integration = get_model("Integration")
    CarrierService = get_model("CarrierService")

    # Not filtered on `enabled`: that flag is company-scoped and this runs with no company
    # in force, and a catalog for a carrier nobody enabled costs a handful of rows.
    #
    # Keyed on the catalogue category, deliberately — not `provides`, which every other
    # carrier lookup uses. This runs during ledger replay, BEFORE the module update's
    # integration registry links `provides` from the manifests, so on a database upgrading
    # past both changes at once `provides` is still empty here. The stored category of a
    # carrier has been "Shipping" throughout, and `supports_shipping()` (each carrier's own
    # code) is what decides below.
    integrations = await Integration.filter(integration_category="Shipping").prefetch_related("module").all()
    synced = 0
    for integration in integrations:
        if not await integration.supports_shipping():
            continue  # provider module not installed, or it doesn't ship
        synced += await CarrierService.sync_for(integration)
    if synced:
        logger.info("Stocked %d carrier service(s) across %d integration(s)", synced, len(integrations))


async def carrier_service_codes_to_records(env):
    """Carry typed service codes onto the CarrierService records that replaced them.

    A service level used to be a free-text code the user typed (``P``, ``TPS``, ``07``)
    — unguessable without the carrier's API docs open. It is now a relation to a synced
    record, so the code lives on that record and the picker shows the carrier's own name
    for it.

    The relation is a new ``carrier_service_id`` column (the additive pass already made
    it); the old text lives in ``carrier_service``, which this reads, matches to a record
    per carrier, and then drops. A code that has no record yet gets one keyed to the
    carrier that used it — named after the code, since the readable name is only known
    once that provider syncs. The next sync renames it in place, matching on the code.

    A row whose carrier was never set has nothing to key its code to; it keeps a blank
    service (which means "cheapest quoted") and is logged.
    """
    conn = env.conn
    CarrierService = get_model("CarrierService")

    for model_name, integration_column in _SERVICE_COLUMNS:
        definition = env.model_registry.get(model_name)
        if definition is None:
            continue  # model not in this DB
        table = definition["_table_name"]

        has_old_column = await conn.fetchval(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = $1 AND column_name = 'carrier_service'",
            table,
        )
        if not has_old_column:
            continue  # fresh database — the text column never existed

        tbl = quote_identifier(table)
        integ_col = quote_identifier(integration_column)
        rows = await conn.fetch(
            f"SELECT id, carrier_service AS code, {integ_col} AS integration_id FROM {tbl} "
            f"WHERE carrier_service IS NOT NULL AND carrier_service <> ''"
        )

        # One record per (carrier, code); rows sharing a code share the record.
        by_key = {}
        orphans = 0
        for row in rows:
            integration_id = row["integration_id"]
            if not integration_id:
                orphans += 1
                continue
            key = (integration_id, row["code"])
            if key in by_key:
                continue
            service = await CarrierService.filter(
                integration=integration_id, code=row["code"]
            ).include_archived().first()
            if service is None:
                service = await CarrierService.create(
                    name=row["code"], code=row["code"], integration=integration_id
                )
            by_key[key] = service.id

        for row in rows:
            service_id = by_key.get((row["integration_id"], row["code"]))
            if service_id:
                await conn.execute(
                    f"UPDATE {tbl} SET carrier_service_id = $1 WHERE id = $2", service_id, row["id"]
                )

        await conn.execute(f"ALTER TABLE {tbl} DROP COLUMN IF EXISTS carrier_service")
        logger.info(
            "Carried %d carrier service code(s) on %s onto records (%d row(s) had no carrier set)",
            len(by_key), model_name, orphans,
        )


async def shipping_mode_to_integration_mode(env):
    """Fold `shipping_mode` into the shared `Integration.integration_mode`.

    Carriers called the live environment Production; it is the same one the rest of the app
    calls Live. A carrier demoted to Test would quote and label against a sandbox, so the
    carry matters even though nothing in a fresh install depends on it.
    """
    from fullfinity.modules.integrations.migrations import carry_mode_column

    return await carry_mode_column(
        env, "shipping_mode", {"Test": "Test", "Production": "Live"}
    )
