# SPDX-License-Identifier: Apache-2.0
"""Integration data migrations, plus the helper each category interface uses to fold its
own Test/Live column into the shared one.

Every category used to carry its own mode field, with its own vocabulary — Test/Production
for shipping, Test/Live for payments, Sandbox/Production for banking, a Use Sandbox boolean
for Sovos. They are one concept, and they are now one field (`Integration.integration_mode`)
so a single `api_base_url` seam can resolve every provider's endpoint and honour one sandbox
override. Each category records a `complex` ledger entry pointing at its own hook, which
calls `carry_mode_column` with its own vocabulary and then drops its column.
"""

import logging
import os
import re

import yaml

from fullfinity.engine.base import get_model
from fullfinity.engine.db import quote_identifier

logger = logging.getLogger(__name__)

# The target vocabulary. A value that maps to neither is a bug in the caller's map, not
# data to guess at.
_MODES = ("Test", "Live")
# Stored Selection values and JSON booleans only — this is interpolated into SQL, so it is
# asserted rather than trusted. Never fed anything but a code-authored literal.
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9 _&.\-]+$")


async def carry_mode_column(env, source_column, value_map, *, default="Test"):
    """Fold a category's own mode column into `Integration.integration_mode`, then drop it.

    `company_scoped` fields are stored as a per-company JSONB map (``{"3": "Production",
    "false": "Test"}``), so this rewrites each company's entry through `value_map` rather
    than copying a scalar — a company piloting in sandbox while another is live keeps both
    answers.

    A stored value the map doesn't name resolves to `default` ("Test"). That direction is
    deliberate: an unreadable value must never be promoted to Live, where the next call
    would transact for real.

    Returns the number of rows carried. A no-op (returns 0) where the old column was never
    created, so it replays safely on a database installed after the change.
    """
    conn = env.conn
    definition = env.model_registry.get("Integration")
    if definition is None:
        return 0  # model not in this DB
    table = definition["_table_name"]

    has_old_column = await conn.fetchval(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = $1 AND column_name = $2",
        table, source_column,
    )
    if not has_old_column:
        return 0  # fresh database — the per-category column never existed

    for stored, mode in value_map.items():
        if not _SAFE_VALUE.match(str(stored)):
            raise ValueError(f"unsafe stored value in mode map: {stored!r}")
        if mode not in _MODES:
            raise ValueError(f"{mode!r} is not one of {_MODES}")
    if default not in _MODES:
        raise ValueError(f"{default!r} is not one of {_MODES}")

    whens = " ".join(f"WHEN '{stored}' THEN '{mode}'" for stored, mode in value_map.items())
    tbl = quote_identifier(table)
    src = quote_identifier(source_column)

    carried = await conn.fetchval(
        f"""
        WITH carried AS (
            UPDATE {tbl} SET integration_mode = (
                SELECT jsonb_object_agg(
                    entry.key,
                    to_jsonb(CASE entry.value #>> '{{}}' {whens} ELSE '{default}' END)
                )
                FROM jsonb_each({tbl}.{src}) AS entry
            )
            WHERE {src} IS NOT NULL
              AND jsonb_typeof({src}) = 'object'
              AND {src} <> '{{}}'::jsonb
            RETURNING 1
        )
        SELECT count(*) FROM carried
        """
    )
    await conn.execute(f"ALTER TABLE {tbl} DROP COLUMN IF EXISTS {src}")
    logger.info("Carried %s onto Integration.integration_mode for %d record(s)", source_column, carried)
    return carried


# The catalogue category an integration was filed under while it was ALSO how code found
# providers, mapped to the kind it meant. Banking is absent on purpose: exchange-rate sync was
# filed under it too, so it never meant "bank feed".
_KIND_OF_LEGACY_CATEGORY = {
    "Online Payment": "payments",
    "Shipping": "shipping",
    "Messaging": "messaging",
    "E-Invoicing": "e_invoicing",
}


async def link_kinds_of_unmanaged_integrations(env):
    """Link the `provides` of every integration no module backs, on the upgrade that
    introduces it.

    One a module backs gets its kinds from its manifest, through the integration registry,
    which every upgrade applies after the schema sync and this ledger's replay — on this
    very upgrade too, with the kinds' table created by then.

    Code used to find providers by `integration_category`; it now asks `provides`, which the
    integration registry links from each module's manifest on every update. An integration
    with NO module (the built-in sandbox payment gateway a demo database ships, a provider
    created through the API) has no manifest, so nothing would ever link it — and every
    payment, carrier or messaging lookup would pass it by from this upgrade on, with nothing
    raised. This links it once, from the category it held.

    Runs before the category renames in this ledger (it reads "Messaging", which becomes
    "Communication"), and during replay — before this module's data is loaded — so the kinds
    are created here from the same data file the load will then match by identifier.
    Idempotent: a kind already linked is linked again as a no-op.
    """
    if env.model_registry.get("IntegrationKind") is None:
        return 0
    Kind = get_model("IntegrationKind")
    Integration = get_model("Integration")

    path = os.path.join(os.path.dirname(__file__), "data", "integration_kinds.yaml")
    with open(path, encoding="utf-8") as fh:
        seeded = yaml.safe_load(fh) or []
    kind_ids = {}
    for row in seeded:
        existing = await Kind.filter(identifier=row["identifier"]).with_fields("id").first()
        if existing is None:
            existing = (await Kind.create(identifier=row["identifier"], code=row["code"], name=row["name"]))[0]
        kind_ids[row["code"]] = existing.id

    linked = 0
    for category, kind in _KIND_OF_LEGACY_CATEGORY.items():
        rows = await (
            Integration.filter(module__isnull=True, integration_category=category)
            .skip_calculated_fields()
            .include_archived()
            .all()
        )
        for row in rows:
            await row.update(provides=[["link", [kind_ids[kind]]]])
            linked += 1
    if linked:
        logger.info("Linked the provider kind of %d integration(s) no module backs", linked)  # i18n: diagnostic
    return linked
