# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Builder data migrations — hooks referenced by `data` ledger entries (schema_changes.yaml).

Pure data passes, run once per DB via the id-clock during `-u all`, each a no-op where it
doesn't apply.
"""

import logging

from fullfinity.engine.context import get_model
from fullfinity.engine.db import quote_identifier

logger = logging.getLogger(__name__)


async def migrate_custom_fields_to_cf_prefix(env):
    """Carry legacy (pre-`cf_`) BASE-MODEL custom fields into the reserved `cf_` namespace.

    A custom field added to a base model becomes a real column on that base table, so a bare
    name could collide with a field a future release adds. New fields are already `cf_`-prefixed
    (CustomField.create); this carries the ones created before that. For each legacy field it:
      1. renames the storage column `<name>` -> `cf_<name>` (or the `_id`/junction for relations),
      2. rewrites every Builder (`module=None`) view reference via the shared carry, and
      3. updates the field's technical `name` (immutability bypassed with the `cf_migration` ctx).

    Custom-MODEL fields are skipped: they live in an isolated `cm_` table with no first-party
    fields, so they have no collision to avoid. No-op on any DB whose base-model custom fields
    are already prefixed (including fresh installs).
    """
    if "CustomField" not in env.model_registry:
        return  # Builder not installed/composed in this DB
    from fullfinity.engine.builder_reference_replay import carry_field_rename

    CustomField = get_model("CustomField")
    prefix = CustomField.CUSTOM_FIELD_PREFIX
    conn = env.conn

    # Only base-model fields need the namespace; skip custom-model fields and already-carried.
    legacy = [cf for cf in await CustomField.filter().all() if cf.target_model_id and not cf.name.startswith(prefix)]
    if not legacy:
        return

    # Pass 1 — rename the physical storage and the field's own technical name. Per-field
    # savepoint so one bad field is skipped, not fatal to -u all. Record what actually carried.
    carried = []  # (model_name, old_name, new_name)
    for cf in legacy:
        old_name = cf.name
        new_name = f"{prefix}{old_name}"
        await conn.execute("SAVEPOINT cf_backfill_field")
        try:
            table = await cf._resolve_table_name()
            if table:
                await _rename_field_storage(conn, cf, table, old_name, new_name)
            await cf.fetch_related("target_model")
            model_name = cf.target_model.name
            await cf.with_ctx(cf_migration=True).update(name=new_name)  # immutability bypassed
            await conn.execute("RELEASE SAVEPOINT cf_backfill_field")
            carried.append((model_name, old_name, new_name))
        except Exception as e:  # noqa: BLE001 — one bad field must not abort the whole upgrade
            await conn.execute("ROLLBACK TO SAVEPOINT cf_backfill_field")
            await conn.execute("RELEASE SAVEPOINT cf_backfill_field")
            logger.warning("cf_ back-migration: skipped field '%s' (%s) — left as-is.", cf.name, e)

    if not carried:
        return
    # Rebuild the registry so the new `cf_` names resolve BEFORE we rewrite view references —
    # the carry re-validates each view against the registry, which must now know the new name.
    await env.build_caches(clear_cache=True)

    # Pass 2 — rewrite Builder (`module=None`) view references old_name -> new_name.
    for model_name, old_name, new_name in carried:
        await carry_field_rename(env, model_name, old_name, new_name)

    logger.info("cf_ back-migration: carried %d base-model custom field(s) to '%s'.", len(carried), prefix)


async def _rename_field_storage(conn, cf, table, old_name, new_name):
    """Rename the physical storage backing a custom field to its `cf_` name.

    Scalar/relation fields own a column (`<name>` or `<name>_id`); a ManyToMany owns a junction
    table whose name embeds the field name (see CustomField._m2m_through_table_name); OneToMany
    owns no storage. All DDL is guarded so it's idempotent and a no-op on a fresh-at-new-name DB.
    """
    if cf.field_type == "OneToMany":
        return  # reverse relation, nothing to rename
    if cf.field_type == "ManyToMany":
        old_junction = f"FkCustom{cf.id}_{old_name.title()}"
        new_junction = f"FkCustom{cf.id}_{new_name.title()}"
        await conn.execute(
            f"DO $$ BEGIN "
            f"IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name='{old_junction}') "
            f"AND NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name='{new_junction}') THEN "
            f"ALTER TABLE {quote_identifier(old_junction)} RENAME TO {quote_identifier(new_junction)}; "
            f"END IF; END $$;"
        )
        return
    suffix = "_id" if cf.field_type in ("ManyToOne", "OneToOne") else ""
    old_col, new_col = old_name + suffix, new_name + suffix
    await conn.execute(
        f"DO $$ BEGIN "
        f"IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='{table}' AND column_name='{old_col}') "
        f"AND NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='{table}' AND column_name='{new_col}') THEN "
        f"ALTER TABLE {quote_identifier(table)} RENAME COLUMN {quote_identifier(old_col)} TO {quote_identifier(new_col)}; "
        f"END IF; END $$;"
    )
