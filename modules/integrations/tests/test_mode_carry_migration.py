# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `integration_mode` complex ledger entries across every category.

Each category used to carry its own Test/Live column with its own vocabulary. `carry_mode_column`
folds one of them into the shared `Integration.integration_mode` and drops it. This rebuilds each
pre-migration column and proves the carry, the per-company map surviving it, the fail-safe on an
unreadable value, and the no-op on a database that never had the column.

Referenced as the fixture by the complex entries in online_payment, shipping_carrier, bank_feed
and einvoice_sovos (since removed) — one shared helper, one shared proof.

Run with:
    ./fullfinity-server -c config.yaml test --module integrations -k ModeCarryMigration
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.integrations.migrations import carry_mode_column


class TestModeCarryMigration(TestCase):
    async def _table(self):
        return self.env.model_registry["Integration"]["_table_name"]

    async def _legacy_column(self, name):
        """Put back the JSONB column the migration removes.

        Through `execute_ddl`, not the raw connection: DDL there strands prepared-statement
        plans and fails some unrelated test later (pinned by core's no-raw-DDL test)."""
        table = await self._table()
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS "{name}" jsonb')

    async def _integration(self, name, category, column, stored):
        """An Integration row holding a pre-migration per-company map in `column`."""
        Integration = get_model("Integration")
        integ = await Integration.create(name=name, integration_category=category)
        table = await self._table()
        # The dict goes in as-is: a jsonb codec is registered on the connection, so handing
        # it a pre-serialised string would store a JSON *string* rather than the map.
        await self.env.conn.execute(
            f'UPDATE {table} SET "{column}" = $1 WHERE id = $2', stored, integ.id
        )
        return integ

    async def _mode_map(self, integration_id):
        table = await self._table()
        return await self.env.conn.fetchval(
            f"SELECT integration_mode FROM {table} WHERE id = $1", integration_id
        )

    async def _column_exists(self, name):
        table = await self._table()
        return bool(
            await self.env.conn.fetchval(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = $1 AND column_name = $2",
                table, name,
            )
        )

    async def test_live_survives_the_carry(self):
        """The one outcome that must not go wrong: a gateway taking real money stays Live."""
        await self._legacy_column("payment_state")
        integ = await self._integration(
            "Carry Gateway", "Online Payment", "payment_state", {"false": "Live"}
        )
        carried = await carry_mode_column(env=self.env, source_column="payment_state",
                                          value_map={"Test": "Test", "Live": "Live"})
        self.assertEqual(carried, 1)
        self.assertEqual(await self._mode_map(integ.id), {"false": "Live"})

    async def test_each_companys_answer_is_carried_independently(self):
        """`company_scoped` means one company can pilot in sandbox while another is live —
        a carry that collapsed the map to one value would silently switch one of them."""
        await self._legacy_column("shipping_mode")
        integ = await self._integration(
            "Carry Carrier", "Shipping", "shipping_mode",
            {"1": "Production", "2": "Test", "false": "Test"},
        )
        await carry_mode_column(env=self.env, source_column="shipping_mode",
                                value_map={"Test": "Test", "Production": "Live"})
        self.assertEqual(
            await self._mode_map(integ.id), {"1": "Live", "2": "Test", "false": "Test"}
        )

    async def test_a_boolean_flag_carries(self):
        """Sovos stored the same choice as a Use Sandbox switch."""
        await self._legacy_column("sovos_sandbox")
        on = await self._integration("Sovos On", "Accounting", "sovos_sandbox", {"false": True})
        off = await self._integration("Sovos Off", "Accounting", "sovos_sandbox", {"false": False})
        await carry_mode_column(env=self.env, source_column="sovos_sandbox",
                                value_map={"true": "Test", "false": "Live"})
        self.assertEqual(await self._mode_map(on.id), {"false": "Test"})
        self.assertEqual(await self._mode_map(off.id), {"false": "Live"})

    async def test_an_unreadable_value_falls_back_to_test_not_live(self):
        """Never promote to Live on a value we can't read — the next call would transact."""
        await self._legacy_column("bank_feed_mode")
        integ = await self._integration(
            "Carry Aggregator", "Banking", "bank_feed_mode", {"false": "Staging"}
        )
        await carry_mode_column(env=self.env, source_column="bank_feed_mode",
                                value_map={"Sandbox": "Test", "Production": "Live"})
        self.assertEqual(await self._mode_map(integ.id), {"false": "Test"})

    async def test_the_old_column_is_dropped(self):
        await self._legacy_column("payment_state")
        await self._integration("Dropped", "Online Payment", "payment_state", {"false": "Test"})
        await carry_mode_column(env=self.env, source_column="payment_state",
                                value_map={"Test": "Test", "Live": "Live"})
        self.assertFalse(await self._column_exists("payment_state"))

    async def test_a_database_that_never_had_the_column_is_a_no_op(self):
        """Replay runs against fresh installs too — the hook must stand down, not fail."""
        self.assertFalse(await self._column_exists("payment_state"))
        self.assertEqual(
            await carry_mode_column(env=self.env, source_column="payment_state",
                                    value_map={"Test": "Test", "Live": "Live"}),
            0,
        )

    async def test_an_unsafe_map_is_refused(self):
        """The map is interpolated into SQL, so it is asserted rather than trusted."""
        await self._legacy_column("payment_state")
        with self.assertRaises(ValueError):
            await carry_mode_column(env=self.env, source_column="payment_state",
                                    value_map={"Test'); DROP TABLE integration; --": "Test"})
        with self.assertRaises(ValueError):
            await carry_mode_column(env=self.env, source_column="payment_state",
                                    value_map={"Test": "Production"})
