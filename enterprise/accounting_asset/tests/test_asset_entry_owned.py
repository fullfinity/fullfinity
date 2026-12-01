# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Guard: an asset's depreciation and disposal entries cannot be cancelled by hand.

Cancel Entry on either took it out of the ledger while the asset's board, book value and
state still counted it. Posted depreciation and a disposal have no undo on the asset, so
the entry is not the user's to cancel; the refusal names the asset.

Run: ./fullfinity-server -c config.yaml test --module accounting_asset -k test_asset_entry_owned
"""
from datetime import date

from fullfinity.engine.base import get_model, UserError
from fullfinity.enterprise.accounting_asset.tests.test_asset import AssetTestBase


class AssetEntryOwnedTest(AssetTestBase):
    async def test_depreciation_and_disposal_entries_are_refused(self):
        Asset = get_model("Asset")
        JE = get_model("JournalEntry")
        asset = await self._asset(acquisition_date=date(2020, 1, 1), original_value=1000.0, method_number=5)
        await asset.action_confirm()
        await asset.update(disposal_date=date(2023, 6, 30), sale_proceeds=0.0)
        await asset.action_dispose()
        asset = await Asset.filter(id=asset.id).prefetch_related("lines").first()

        entry_ids = [line.journal_entry_id for line in asset.lines if line.journal_entry_id]
        entry_ids.append(asset.disposal_entry_id)
        self.assertGreater(len(entry_ids), 1)
        for entry_id in entry_ids:
            entry = await JE.filter(id=entry_id).first()
            self.assertEqual(entry.owner_count, 1)
            with self.assertRaises(UserError) as caught:
                await entry.action_cancel()
            self.assertIn(asset.name, str(caught.exception))
            self.assertEqual((await JE.filter(id=entry_id).first()).state, "Posted")
