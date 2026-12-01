# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The chain mechanism, with no document type in sight.

This module is country-neutral AND channel-neutral: it numbers and chains *documents*, and
knows nothing about tills or invoices. These tests hold it to that — they use no POS, no
register and no sale, because a company that signs its invoices and never installs a point of
sale must be able to.

The chain exercised end-to-end through real sales lives in `pos_fiscal`, which is where the
documents are.

Run with:
    ./fullfinity-server -c config.yaml test --module fiscal
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class FiscalCoreTests(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.Series = get_model("FiscalSeries")
        cls.Event = get_model("FiscalEvent")
        cls.company = await get_model("Company").filter().first()

    async def _series(self, document_type="Sale"):
        return (await self.Series.create(
            name=f"Series {uuid.uuid4().hex[:6]}", code=f"S{uuid.uuid4().hex[:4].upper()}",
            document_type=document_type, company=self.company.id,
        ))[0]

    async def test_numbering_is_gapless_and_starts_at_one(self):
        """A gap in a fiscal sequence is the thing an inspector looks for. Numbers come from
        the series, not from a row count, so a rolled-back document cannot consume one."""
        series = await self._series()
        issued = [await series.next_number() for _ in range(5)]
        self.assertEqual(issued, [1, 2, 3, 4, 5])

    async def test_two_series_number_independently(self):
        """Sales and credit notes are separate sequences; sharing a counter would put gaps in
        both."""
        sales, refunds = await self._series("Sale"), await self._series("Refund")
        self.assertEqual([await sales.next_number(), await sales.next_number()], [1, 2])
        self.assertEqual(await refunds.next_number(), 1)

    async def test_resolve_ignores_a_register_it_knows_nothing_about(self):
        """`register_id` is accepted so a POS caller need not know which modules are
        installed, and ignored here — `pos_fiscal` overrides this to honour it."""
        series = await self._series()
        found = await self.Series.resolve(self.company.id, "Sale", register_id=999999)
        self.assertIsNotNone(found)
        self.assertEqual(found.id, series.id)

    async def test_an_unfiscalized_company_resolves_to_nothing(self):
        """The normal state for most of the world, and every caller treats it as 'not
        fiscalized' rather than an error."""
        self.assertIsNone(await self.Series.resolve(self.company.id, "NoSuchDocumentType"))
        self.assertIsNone(await self.Series.resolve(None))

    async def test_the_event_registry_chains(self):
        """Each event carries the previous digest, so removing one from the middle is
        detectable — that is the whole property."""
        await self._series()
        first = await self.Event.record("Session Opened", self.company.id, detail="one")
        second = await self.Event.record("Session Closed", self.company.id, detail="two")
        self.assertIsNotNone(first)
        self.assertEqual(second.previous_digest, first.digest)
        self.assertNotEqual(first.digest, second.digest)

    async def test_events_are_not_kept_for_an_unfiscalized_company(self):
        """Callers log unconditionally without asking whether the company is fiscalized, so
        this has to be the no-op rather than an error."""
        other = (await get_model("Company").create(name=f"Unfiscalized {uuid.uuid4().hex[:6]}"))[0]
        self.assertIsNone(await self.Event.record("Session Opened", other.id))

    async def test_the_base_stores_no_register_column(self):
        """The seam that made this module channel-neutral: a register is a POS concept, so it
        is contributed by `pos_fiscal` rather than declared here.

        Asserted against the class this module DEFINES, not `get_model("FiscalEvent")`. That
        one is composed per database, so with `pos_fiscal` installed it IS the subclass and
        the assertion quietly became "no POS module is installed" rather than "fiscal declares
        no register" — true under `--module fiscal` and false in a full run, which is exactly
        the kind of module-selection artefact a shared install is supposed to surface.
        Composition builds a new class with `type()` and leaves the defining one alone, so
        the import below is the base seam whatever else is installed.
        """
        from fullfinity.enterprise.fiscal.models.fiscal_event import FiscalEvent

        self.assertEqual(await FiscalEvent._event_columns(123), {})
