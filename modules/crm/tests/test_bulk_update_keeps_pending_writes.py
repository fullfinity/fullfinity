# SPDX-License-Identifier: Apache-2.0
"""A bulk update must not discard a write still pending on one of its records.

`update()` may DEFER the SQL — the value lands on the record and the statement is buffered
until the next flush. If a multi-record `update()` then touches that same record, the
pending value has to survive: it was accepted, and nothing told the caller otherwise.

Surfaced by the write-coherence sweep's bulk pass, as a record holding a value its row did
not have:

    Shift.cost_multiplier: record holds 7.5 but the row says 1.0 (after bulk set name)

which is the worst shape available — the caller's write appears to have been accepted, the
record agrees, and the database never receives it.

Run with:
    ./fullfinity-server -c config.yaml test --module crm -k test_bulk_update_keeps_pending
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class TestBulkUpdateKeepsPendingWrites(TestCase):
    async def _lead(self, name, probability):
        CrmLead = get_model("CrmLead")
        lead = await CrmLead.create(name=name, probability=probability, opportunity_amount=1000)
        return lead[0] if not hasattr(lead, "id") else lead

    async def test_a_pending_write_survives_a_bulk_update_of_the_same_record(self):
        CrmLead = get_model("CrmLead")
        first = await self._lead("Bulk Pending A", 50)
        second = await self._lead("Bulk Pending B", 50)

        await first.update(probability=75)          # may be deferred, not yet in the row
        await CrmLead.update([first, second], description="bulk touched")
        await CrmLead.flush()

        row = await env_ctx.get().conn.fetchrow(
            f'SELECT probability, description FROM "{CrmLead._table_name}" WHERE id = $1',
            first.id,
        )
        self.assertEqual(row["description"], "bulk touched")
        self.assertEqual(
            float(row["probability"]), 75.0,
            "the pending single-record write was dropped when a bulk update touched the record",
        )

    async def test_the_record_and_the_row_agree_afterwards(self):
        CrmLead = get_model("CrmLead")
        first = await self._lead("Bulk Pending C", 50)
        second = await self._lead("Bulk Pending D", 50)

        await first.update(probability=75)
        await CrmLead.update([first, second], description="bulk touched")
        await CrmLead.flush()

        row = await env_ctx.get().conn.fetchrow(
            f'SELECT probability FROM "{CrmLead._table_name}" WHERE id = $1', first.id
        )
        self.assertEqual(float(first.probability), float(row["probability"]))

    async def test_the_bulk_value_lands_on_every_record(self):
        """The control: a bulk write must reach ALL its records, not just the first."""
        CrmLead = get_model("CrmLead")
        first = await self._lead("Bulk Pending E", 50)
        second = await self._lead("Bulk Pending F", 50)

        await CrmLead.update([first, second], description="reaches both")
        await CrmLead.flush()

        for record in (first, second):
            row = await env_ctx.get().conn.fetchrow(
                f'SELECT description FROM "{CrmLead._table_name}" WHERE id = $1', record.id
            )
            self.assertEqual(row["description"], "reaches both")
            self.assertEqual(record.description, "reaches both")
