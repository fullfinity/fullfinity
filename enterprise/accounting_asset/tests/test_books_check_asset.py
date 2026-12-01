# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Books check: a running asset's board writes off exactly cost − salvage value.

Run:
    ./fullfinity-server -c config.yaml test --module accounting_asset -k test_books_check_asset
"""

from fullfinity.engine.base import Model, get_model

from fullfinity.enterprise.accounting_asset.tests.test_asset import AssetTestBase


class TestBooksCheckAsset(AssetTestBase):
    async def _findings(self, check):
        found = await get_model("BooksCheck").run(self.company.id)
        return found, [item for item in found if item["check"] == check]

    async def test_a_running_asset_reconciles(self):
        asset = await self._asset(original_value=1000.0, salvage_value=100.0, method="Declining", declining_factor=2.0)
        await asset.action_confirm()
        await asset.action_post_depreciation()
        found, _ = await self._findings("Depreciation board")
        self.assertEqual(found, [])

    async def test_a_board_that_does_not_add_up_is_reported(self):
        asset = await self._asset(original_value=1000.0, salvage_value=100.0)
        await asset.action_confirm()
        line = await get_model("AssetDepreciationLine").filter(asset=asset.id, state="Draft").first()
        await line.update(amount=line.amount - 3.0)
        _found, board = await self._findings("Depreciation board")
        self.assertEqual(len(board), 1, _found)
        self.assertEqual(board[0]["record_ids"], [asset.id])
        self.assertAlmostEqual(board[0]["first"], 900.0, places=2)
        self.assertAlmostEqual(board[0]["second"], 897.0, places=2)

    async def test_a_book_value_that_does_not_add_up_is_reported(self):
        Asset = get_model("Asset")
        asset = await self._asset(original_value=1000.0)
        await asset.action_confirm()
        await Model.flush("Asset")
        await self.env.conn.execute(
            f'UPDATE "{Asset._table_name}" SET book_value = book_value + 7 WHERE id = $1', asset.id,
        )
        _found, book = await self._findings("Asset book value")
        self.assertEqual(len(book), 1, _found)
        self.assertAlmostEqual(book[0]["difference"], -7.0, places=2)
