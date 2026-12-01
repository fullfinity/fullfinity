# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float


class BooksCheckAsset(Model):
    """Fixed assets: a running asset's depreciation board writes off exactly its depreciable
    amount (cost − salvage value), and its book value plus what has been depreciated is its
    cost."""

    __inherit__ = "BooksCheck"

    async def checks(cls, company):
        found = await super().checks(company)
        found += await cls._check_depreciation_boards(company)
        return found

    async def _check_depreciation_boards(cls, company):
        assets = (
            await get_model("Asset")
            .filter(company=company.id, state__in=["Running", "Closed"])
            .prefetch_related("lines", "currency")
            .all()
        )
        found = []
        for asset in assets:
            if asset.state == "Running":
                # A disposed asset is Closed with the unrun tail of its board dropped, so the
                # whole board is only promised while the asset runs.
                found += cls.compare(
                    company, t("Depreciation board"), asset.name,
                    t("Depreciable amount"), max(round_float(
                        asset.original_value - asset.salvage_value,
                        rounding=(asset.currency.rounding if asset.currency else None) or 0.01,
                    ), 0.0),
                    t("Board total"), sum(line.amount for line in asset.lines or []),
                    "Asset", [asset.id], currency=asset.currency,
                )
            found += cls.compare(
                company, t("Asset book value"), asset.name,
                t("Cost"), asset.original_value,
                t("Book value plus depreciation"), asset.book_value + asset.depreciated_value,
                "Asset", [asset.id], currency=asset.currency,
            )
        return found
