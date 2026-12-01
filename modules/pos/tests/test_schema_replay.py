# SPDX-License-Identifier: Apache-2.0
"""Fixture tests for the POS `complex` ledger hooks (schema_changes.yaml).

A complex entry runs a hand-written hook whose correctness is only checkable by example, so
the schema gate requires a fixture that exercises it on a real database.

Run with:
    ./fullfinity-server -c config.yaml test --module pos -k schema_replay
"""

from fullfinity.engine.base import get_model

# ABSOLUTE: the runner loads a test file with no parent package, so a relative import raises
# at load time — and the run still reports OK, with only the exit code dissenting.
from fullfinity.modules.pos.migrations import move_terminal_reference_to_register
from fullfinity.modules.pos.tests.test_pos_cash_sale import PosTestBase


class MoveTerminalReferenceTest(PosTestBase):
    """`complex` id=1: carry each till's card reader from the junction onto the register.

    The reader hung off the register↔tender link, one per (register, tender) pair — a finer
    grain than the hardware has, and the reason accepted tenders had to be edited as a
    two-column grid. The column is dropped by this ledger entry, so the fixture rebuilds it,
    seeds it, and asserts the value survives onto `PosRegister`.
    """

    async def _register(self, name):
        # PosTestBase already stands up the company, journals and accounts a register needs.
        return await self._make_register()

    async def _tender(self, name):
        return (await self.PosTenderType.create(
            name=f"{name} {self.company.id}", kind="Card",
            journal=self.cash_tender.journal_id, company=self.company.id,
        ))[0]

    async def _link(self, register, tender, reference):
        await self.env.conn.execute(
            "INSERT INTO fkposregistertendertype (pos_register_id, pos_tender_type_id, terminal_reference) "
            "VALUES ($1, $2, $3)",
            register.id, tender.id, reference,
        )

    async def test_reader_is_carried_onto_the_register(self):
        register = await self._register("ReplayTill")
        tender = await self._tender("Replay Card")
        await self.execute_ddl(
            "ALTER TABLE fkposregistertendertype ADD COLUMN IF NOT EXISTS terminal_reference varchar(120)"
        )
        try:
            await self._link(register, tender, "tmr_abc123")

            await move_terminal_reference_to_register(self.env)

            fresh = await get_model("PosRegister").filter(id=register.id).bypass_cache().first()
            self.assertEqual(fresh.terminal_reference, "tmr_abc123")
        finally:
            await self.execute_ddl("ALTER TABLE fkposregistertendertype DROP COLUMN IF EXISTS terminal_reference")

    async def test_a_second_differing_reader_does_not_overwrite_the_first(self):
        """No till should have two, but if one does the first wins and the rest are logged —
        silently picking one would hide a real configuration."""
        register = await self._register("TwoReaders")
        first = await self._tender("Card A")
        second = await self._tender("Card B")
        await self.execute_ddl(
            "ALTER TABLE fkposregistertendertype ADD COLUMN IF NOT EXISTS terminal_reference varchar(120)"
        )
        try:
            await self._link(register, first, "tmr_first")
            await self._link(register, second, "tmr_second")

            await move_terminal_reference_to_register(self.env)

            fresh = await get_model("PosRegister").filter(id=register.id).bypass_cache().first()
            self.assertEqual(fresh.terminal_reference, "tmr_first")
        finally:
            await self.execute_ddl("ALTER TABLE fkposregistertendertype DROP COLUMN IF EXISTS terminal_reference")

    async def test_blank_references_are_ignored(self):
        register = await self._register("BlankTill")
        tender = await self._tender("Blank Card")
        await self.execute_ddl(
            "ALTER TABLE fkposregistertendertype ADD COLUMN IF NOT EXISTS terminal_reference varchar(120)"
        )
        try:
            await self._link(register, tender, "   ")

            await move_terminal_reference_to_register(self.env)

            fresh = await get_model("PosRegister").filter(id=register.id).bypass_cache().first()
            self.assertFalse(fresh.terminal_reference)
        finally:
            await self.execute_ddl("ALTER TABLE fkposregistertendertype DROP COLUMN IF EXISTS terminal_reference")

    async def test_no_op_once_the_column_is_gone(self):
        """The normal state after replay, and on every fresh install — it must not raise."""
        await move_terminal_reference_to_register(self.env)
