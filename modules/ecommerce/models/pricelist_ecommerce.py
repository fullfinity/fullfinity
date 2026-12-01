# SPDX-License-Identifier: Apache-2.0
"""What the catalogue index needs to know about a pricelist, and when to invalidate it.

Two flags and a set of write hooks. The flags are stored rather than computed on read
because the storefront asks about them on every request that sorts or filters by price,
and both answers change only when a rule is edited.
"""

from fullfinity.engine.base import *


class PricelistEcommerce(Model):
    """Extends Pricelist with the catalogue index's bookkeeping."""

    __inherit__ = "Pricelist"

    catalog_indexed = Boolean(
        default=False,
        description="Catalogue Indexed",
        hint=(
            "Whether every product has a materialised price on this list. The storefront "
            "only sorts and filters by price once this is true — an incomplete index would "
            "silently omit products from the grid."
        ),
    )
    date_sensitive = Boolean(
        default=False,
        description="Has Dated Rules",
        hint=(
            "Whether any rule on this list starts or ends on a date. Prices on such a list "
            "are answers for a particular day, so indexed prices expire at midnight."
        ),
    )

    async def recompute_date_sensitivity(self):
        """Whether any of this list's rules is bounded by a date.

        Recomputed from the items rather than tracked incrementally: it is a single scan of
        rows we have already loaded, and an incremental counter that drifts would silently
        stop expiring prices at midnight — the failure nobody would look for.
        """
        for record in self:
            await record.fetch_related("items")
            sensitive = any(
                item.date_start or item.date_end for item in (record.items or [])
            )
            if bool(record.date_sensitive) != sensitive:
                await record.update(date_sensitive=sensitive)

    async def create(cls, records):
        result = await super().create(records)
        # A new list has no index; the refresh job builds it. Until then the storefront
        # falls back to list-price ordering rather than showing a half-built grid.
        for record in result:
            await record.update(catalog_indexed=False)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        # `currency` changes the money the numbers are in; `active` changes whether the list
        # is indexed at all. Neither changes an amount, so neither invalidates — but a
        # currency change does mean the cached figures are labelled differently, which the
        # storefront reads off the pricelist, not off the index.
        return result


class PricelistItemEcommerce(Model):
    """Extends PricelistItem to invalidate the catalogue index when a rule changes.

    Rule edits are the wide invalidation: one rule can reprice the entire catalogue, so
    these mark the pricelist's rows stale and leave the arithmetic to the refresh job.
    Doing it inline would make saving an "All Products" rule wait on every product in the
    shop, and the shopper-visible cost of deferring is an ordering that lags by minutes
    while every displayed price stays correct.
    """

    __inherit__ = "PricelistItem"

    async def _invalidate(cls, records):
        CatalogPrice = get_model("CatalogPrice")
        pricelist_ids = {record.pricelist_id for record in records if record.pricelist_id}
        for pricelist_id in pricelist_ids:
            await CatalogPrice.mark_stale(pricelist_id=pricelist_id)

        Pricelist = get_model("Pricelist")
        for pricelist_id in pricelist_ids:
            pricelist = await Pricelist.filter(id=pricelist_id).first()
            if pricelist is not None:
                await pricelist.recompute_date_sensitivity()

    async def create(cls, records):
        result = await super().create(records)
        await cls._invalidate(result)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        await cls._invalidate(records)
        return result

    async def delete(cls, records):
        # Read the owners BEFORE the rows go, or there is nothing left to invalidate.
        pricelist_ids = {record.pricelist_id for record in records if record.pricelist_id}
        result = await super().delete(records)

        CatalogPrice = get_model("CatalogPrice")
        Pricelist = get_model("Pricelist")
        for pricelist_id in pricelist_ids:
            await CatalogPrice.mark_stale(pricelist_id=pricelist_id)
            pricelist = await Pricelist.filter(id=pricelist_id).first()
            if pricelist is not None:
                await pricelist.recompute_date_sensitivity()
        return result
