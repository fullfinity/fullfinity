# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class JournalEntryAsset(Model):
    """An asset's depreciation and disposal entries belong to the asset: its book value,
    board and state are computed from them, so cancelling one by hand leaves the asset
    claiming depreciation the ledger no longer has. A depreciation entry names the ASSET,
    the record a user acts through, not its schedule line."""

    __inherit__ = "JournalEntry"

    async def _entry_owners(cls, entry_ids) -> dict:
        owners = await super()._entry_owners(entry_ids)
        if entry_ids:
            ids = list(entry_ids)
            await cls._add_entry_owners(
                owners, entry_ids,
                get_model("Asset").filter(disposal_entry__in=ids),
                lambda asset: [asset.disposal_entry_id],
            )
            await cls._add_entry_owners(
                owners, entry_ids,
                get_model("AssetDepreciationLine").filter(journal_entry__in=ids).prefetch_related("asset"),
                lambda line: [line.journal_entry_id],
                owner_of=lambda line: line.asset,
            )
        return owners
