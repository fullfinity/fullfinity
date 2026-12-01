# SPDX-License-Identifier: Apache-2.0
"""
Archivable Location / Warehouse.

Both gained an `active` Boolean, which auto-enables soft-delete: archived records
(active=False) are excluded from normal reads and only returned via include_archived().
This lets a decommissioned location/warehouse be retired without deleting it (which
would orphan historical stock moves and valuation layers).

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory -k test_archivable
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestLocationArchivable(TestCase):
    async def test_archived_location_excluded_then_included(self):
        Location = get_model("Location")
        loc = await Location.create(name="Archivable Zone A", location_type="Storage")

        # Visible while active.
        self.assertIsNotNone(await Location.filter(id=loc.id).first())

        # Archive it → excluded from default reads.
        await loc.update(active=False)
        self.assertIsNone(await Location.filter(id=loc.id).first())

        # ...but still retrievable with include_archived() (history preserved).
        self.assertIsNotNone(await Location.filter(id=loc.id).include_archived().first())

        # Unarchive restores visibility.
        archived = await Location.filter(id=loc.id).include_archived().first()
        await archived.update(active=True)
        self.assertIsNotNone(await Location.filter(id=loc.id).first())


class TestWarehouseArchivable(TestCase):
    async def test_archived_warehouse_excluded_then_included(self):
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        company = await Company.create(name="Archive WH Co")
        wh = await Warehouse.create(name="Archivable WH", code="ARC-WH", company=company)

        self.assertIsNotNone(await Warehouse.filter(id=wh.id).first())

        await wh.update(active=False)
        self.assertIsNone(await Warehouse.filter(id=wh.id).first())
        self.assertIsNotNone(await Warehouse.filter(id=wh.id).include_archived().first())
