# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The fiscal chain — the properties every regime is actually asking about.

Not "does it write a row", but: are the numbers gapless, is the order fixed, does an altered
sale become detectable, and does a retried finalize stay idempotent. Those are what an
inspector's question reduces to, and they are testable without any country's rules.

Run with:
    ./fullfinity-server -c config.yaml test --module pos_fiscal
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# ABSOLUTE: the runner loads a test file with no parent package, so a relative import raises
# at load time — and the run still reports OK, with only the exit code dissenting.
from fullfinity.modules.pos.tests.test_pos_cash_sale import PosTestBase


class FiscalChainTests(PosTestBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.Series = get_model("FiscalSeries")
        cls.Record = get_model("FiscalRecord")
        cls.Event = get_model("FiscalEvent")

    async def _series(self, document_type="Sale"):
        return (await self.Series.create(
            name=f"{document_type} {uuid.uuid4().hex[:4]}",
            code=f"S{uuid.uuid4().hex[:3].upper()}",
            document_type=document_type,
            company=self.company.id,
        ))[0]

    async def _sale(self, register, session, variant, amount=50.0):
        """Returns (receipt, sale). The receipt payload carries no uuid, so the sale is
        looked up by the one we handed in."""
        sale_uuid = f"fx-{uuid.uuid4().hex[:8]}"
        receipt = await self.PosSale.checkout(
            register.id, session["id"],
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": amount}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": amount}],
            sale_uuid=sale_uuid,
        )
        return receipt, await self.PosSale.filter(uuid=sale_uuid).first()

    async def _ready(self):
        _, variant = await self._make_product(50.0)
        await self._add_stock(variant, 50)
        register = await self._make_register()
        session = await self.RegisterSession.open_for(register.id, opening_float=0.0)
        return register, session, variant

    # ---------------------------------------------------------------- not fiscalized

    async def test_a_company_with_no_series_is_simply_not_fiscalized(self):
        """The normal state for most of the world. Selling must not require a fiscal setup,
        and must not raise for the absence of one."""
        register, session, variant = await self._ready()
        receipt, sale = await self._sale(register, session, variant)
        self.assertEqual(receipt["state"], "Done")
        self.assertIsNone(sale.fiscal_record_id)

    # ---------------------------------------------------------------- gapless numbering

    async def test_numbers_run_without_gaps_or_repeats(self):
        """The property the whole module exists for. A repeat is worse than a hole — it means
        two documents claim to be the same one."""
        await self._series()
        register, session, variant = await self._ready()
        for _ in range(4):
            await self._sale(register, session, variant)

        records = await self.Record.filter(company=self.company.id).order_by("id ASC").all()
        numbers = [r.sequence_number for r in records]
        self.assertEqual(numbers, list(range(1, len(numbers) + 1)), numbers)
        self.assertEqual(len(set(numbers)), len(numbers), "a number was handed out twice")

    async def test_a_refund_numbers_in_its_own_series(self):
        """Document types run independent counts — a refund is not receipt number 5."""
        await self._series("Sale")
        refunds = await self._series("Refund")
        register, session, variant = await self._ready()
        _, sale = await self._sale(register, session, variant)
        await self.PosSale.refund_to_original(sale.uuid, session["id"])

        refund_records = await self.Record.filter(series=refunds.id).all()
        self.assertTrue(refund_records)
        self.assertEqual(refund_records[0].sequence_number, 1)

    # ---------------------------------------------------------------- the chain

    async def test_each_record_chains_onto_the_one_before(self):
        await self._series()
        register, session, variant = await self._ready()
        for _ in range(3):
            await self._sale(register, session, variant)

        records = await self.Record.filter(company=self.company.id).order_by("id ASC").all()
        # "No previous link" round-trips through a Char as '', not NULL — assert the meaning
        # rather than the storage, and let `verify_series` be what normalizes it.
        self.assertFalse(records[0].previous_digest)
        for earlier, later in zip(records, records[1:]):
            self.assertEqual(later.previous_digest, earlier.digest)

    async def test_verify_reports_a_clean_chain(self):
        series = await self._series()
        register, session, variant = await self._ready()
        for _ in range(3):
            await self._sale(register, session, variant)
        result = await self.Record.verify_series(series.id)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["checked"], 3)

    async def test_an_altered_record_is_detected(self):
        """The point of a chain. Editing what was hashed must make the link stop verifying —
        and name WHERE, so an audit has somewhere to look."""
        series = await self._series()
        register, session, variant = await self._ready()
        for _ in range(3):
            await self._sale(register, session, variant)

        records = await self.Record.filter(series=series.id).order_by("id ASC").all()
        middle = records[1]
        # Reach past `_controlled_edits` deliberately: the test is whether tampering is
        # DETECTED, not whether the ORM happens to permit it.
        await self.env.conn.execute(
            f"UPDATE {self.Record._table_name} SET canonical = $1 WHERE id = $2",
            '{"tampered":true}', middle.id,
        )
        result = await self.Record.verify_series(series.id)
        self.assertFalse(result["ok"])
        self.assertEqual(result["broken_at"], middle.document_number)

    async def test_the_canonical_payload_is_kept_so_an_audit_can_re_derive(self):
        """A digest nobody can reproduce is a number, not evidence."""
        series = await self._series()
        register, session, variant = await self._ready()
        await self._sale(register, session, variant)
        record = await self.Record.filter(series=series.id).first()
        self.assertTrue(record.canonical)
        self.assertEqual(await self.Record._digest(record.canonical, None), record.digest)

    # ---------------------------------------------------------------- idempotency

    async def test_a_resynced_sale_does_not_append_twice(self):
        """The offline queue re-sends on retry, and `checkout` is idempotent on uuid. Minting
        has to be too, or a replayed sale burns a number and forks the chain."""
        await self._series()
        register, session, variant = await self._ready()
        sale_uuid = f"replay-{uuid.uuid4().hex[:8]}"
        for _ in range(2):
            await self.PosSale.checkout(
                register.id, session["id"],
                lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 50.0}],
                tenders=[{"tender_type_id": self.cash_tender.id, "amount": 50.0}],
                sale_uuid=sale_uuid,
            )
        records = await self.Record.filter(company=self.company.id).all()
        self.assertEqual(len(records), 1)

    # ---------------------------------------------------------------- receipt + Z report

    async def test_the_document_number_reaches_the_receipt(self):
        await self._series()
        register, session, variant = await self._ready()
        receipt, _ = await self._sale(register, session, variant)
        labels = {b.get("label") for b in receipt["blocks"]}
        self.assertIn("Doc", labels)
        self.assertIn("Chain", labels)

    async def test_closing_a_session_mints_a_z_record_and_reaches_the_report(self):
        """The Z report is the closure artifact an inspector asks for, so it is a numbered
        document in its own right — not merely a printout."""
        await self._series("Sale")
        await self._series("Session Report")
        register, session, variant = await self._ready()
        await self._sale(register, session, variant)

        record = await self.RegisterSession.filter(id=session["id"]).first()
        await record.action_close(counted_cash=50.0)

        report = await record.report()
        labels = {b.get("label") for b in report["blocks"]}
        self.assertIn("Document", labels)
        self.assertIn("Chain", labels)

    # ---------------------------------------------------------------- events

    async def test_the_event_log_records_and_chains(self):
        await self._series()
        register, session, variant = await self._ready()
        await self._sale(register, session, variant)

        events = await self.Event.filter(company=self.company.id).order_by("id ASC").all()
        self.assertTrue(events)
        self.assertIn("Sale Recorded", {e.kind for e in events})
        for earlier, later in zip(events, events[1:]):
            self.assertEqual(later.previous_digest, earlier.digest)

    async def test_no_events_are_kept_for_an_unfiscalized_company(self):
        """A registry exists to answer a regime's question. Without one there is no question,
        and logging every till in the world would be a cost with no reader."""
        register, session, variant = await self._ready()
        await self._sale(register, session, variant)
        self.assertEqual(await self.Event.filter(company=self.company.id).count(), 0)
