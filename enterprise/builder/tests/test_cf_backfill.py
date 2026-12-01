# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Fixture for the `cf_` back-migration (schema_changes.yaml id 1).

Proves migrate_custom_fields_to_cf_prefix carries a legacy (pre-prefix) base-model custom field
into the reserved namespace: the storage column AND the field's technical name, leaving the DB
consistent. The view-reference half (rewriting module=None Builder views that referenced the old
name) is proven independently by CarryReplayTest in modules/core — the migration composes that
same carry. Runs under the test license bypass so the enterprise Builder models are available.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import env_ctx, get_model
from fullfinity.enterprise.builder.migrations import migrate_custom_fields_to_cf_prefix


async def _column_exists(env, table, column):
    row = await env.conn.fetchrow(
        "SELECT 1 FROM information_schema.columns WHERE table_name=$1 AND column_name=$2", table, column
    )
    return row is not None


class CfBackfillTest(TestCase):
    async def test_backfill_carries_column_and_name(self):
        env = env_ctx.get()
        contact_reg = await get_model("ModelRegistry").filter(name="Contact").first()
        table = contact_reg.table_name

        # New base-model fields auto-prefix; create one, then downgrade it to the pre-`cf_`
        # legacy state a DB built by old code would have — bare column + bare stored name.
        cf = await get_model("CustomField").create(
            label="Legacy Prio", field_type="Char", target_model=contact_reg.id,
        )
        cf = cf[0] if hasattr(cf, "__getitem__") else cf
        prefixed = cf.name                    # cf_legacy_prio
        bare = prefixed[len("cf_"):]          # legacy_prio
        await self.execute_ddl(f'ALTER TABLE "{table}" RENAME COLUMN "{prefixed}" TO "{bare}"')
        await env.conn.execute("UPDATE customfield SET name=$1 WHERE id=$2", bare, cf.id)

        # Legacy state confirmed.
        self.assertTrue(await _column_exists(env, table, bare))
        self.assertFalse(await _column_exists(env, table, prefixed))

        await migrate_custom_fields_to_cf_prefix(env)

        # Column carried bare -> cf_, and the field's technical name carried with it.
        self.assertTrue(await _column_exists(env, table, prefixed))
        self.assertFalse(await _column_exists(env, table, bare))
        reloaded = await get_model("CustomField").filter(id=cf.id).first()
        self.assertEqual(reloaded.name, prefixed)

    async def test_idempotent_and_skips_already_prefixed(self):
        env = env_ctx.get()
        # A normally-created field is already cf_ — the migration must leave it untouched and be
        # a no-op on a second run.
        contact_reg = await get_model("ModelRegistry").filter(name="Contact").first()
        cf = await get_model("CustomField").create(
            label="Already Prefixed", field_type="Char", target_model=contact_reg.id,
        )
        cf = cf[0] if hasattr(cf, "__getitem__") else cf
        name_before = cf.name
        self.assertTrue(name_before.startswith("cf_"))

        await migrate_custom_fields_to_cf_prefix(env)  # no legacy fields -> no-op
        await migrate_custom_fields_to_cf_prefix(env)  # idempotent

        reloaded = await get_model("CustomField").filter(id=cf.id).first()
        self.assertEqual(reloaded.name, name_before)

    async def test_custom_model_fields_are_left_bare(self):
        """A field on a CUSTOM model lives in an isolated cm_ table with no first-party fields to
        collide with, so it keeps its bare name — the migration must not touch it."""
        env = env_ctx.get()
        cm = await get_model("CustomModel").create(name="Widget", display_name="Widget")
        cm = cm[0] if hasattr(cm, "__getitem__") else cm
        cf = await get_model("CustomField").create(
            label="Color", field_type="Char", custom_model=cm.id,
        )
        cf = cf[0] if hasattr(cf, "__getitem__") else cf
        self.assertFalse(cf.name.startswith("cf_"))  # custom-model field is NOT prefixed

        await migrate_custom_fields_to_cf_prefix(env)

        reloaded = await get_model("CustomField").filter(id=cf.id).first()
        self.assertEqual(reloaded.name, cf.name)  # untouched
