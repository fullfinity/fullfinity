# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from datetime import date


class ProductVariantRentalAssetInventory(Model):
    """Registering a warehouse-tracked fleet moves its value from stock into fixed assets.

    The units are counted where the warehouse holds them (the owned pool rental already reads
    for availability). Units still carrying value in stock — received while the item was
    valued automatically — enter fixed assets at exactly that value, and leave inventory in
    the same step: their open cost layers give it up, and one entry reclassifies it,
    Dr fixed asset / Cr stock valuation. The value moves; it is never on the books twice.
    Units that carry none (received once the item tracked quantity only) start at the item's
    cost, as in the base fleet.
    """

    __inherit__ = "ProductVariant"

    async def _stock_conversion(self, company, units):
        """[(layer, quantity, value)] — what converting ``units`` valued units takes from the
        open cost layers, oldest first; the last unit out of a layer takes all it has left."""
        layers = await get_model("CostLayer").filter(
            product_variant=self.id, company=company.id, remaining_value__gt=0, remaining_qty__gt=0
        ).order_by("valuation_date ASC", "id ASC").all()
        taken = []
        left = units
        for layer in layers:
            if left <= 1e-9:
                break
            take = min(layer.remaining_qty, left)
            value = (
                layer.remaining_value
                if take >= layer.remaining_qty - 1e-9
                else round(layer.remaining_value * take / layer.remaining_qty, 2)
            )
            taken.append((layer, take, value))
            left -= take
        return taken

    async def _valued_units(self, company):
        rows = await get_model("CostLayer").filter(
            product_variant=self.id, company=company.id, remaining_value__gt=0, remaining_qty__gt=0
        ).values_list("remaining_qty", flat=True).all()
        return int(round(sum(float(q) for q in rows)))

    async def _link_fleet_serials(self, company, assets):
        """For an item tracked by serial number, each new asset IS one of the serials the
        company holds (on the shelf or out on rent) that no running asset is yet — so a lost
        serial disposes of exactly its own asset. Named after it, too."""
        await self.fetch_related("product")
        if not self.product or self.product.tracking != "Serial" or not assets:
            return
        Asset = get_model("Asset")
        linked = set(
            await Asset.filter(
                rental_variant=self.id, rental_lot__isnull=False, disposal_entry__isnull=True
            ).values_list("rental_lot", flat=True).all()
        )
        levels = await get_model("StockLevel").filter(
            product_variant=self.id,
            lot__isnull=False,
            quantity__gt=0,
            location__location_type="Storage",
            location__warehouse__company=company.id,
        ).prefetch_related("lot").all()
        serials = sorted(
            {level.lot.id: level.lot for level in levels if level.lot.id not in linked}.values(),
            key=lambda lot: lot.name or "",
        )
        for asset, lot in zip(assets, serials):
            await asset.update(rental_lot=lot, name=f"{self.name} {lot.name}")

    async def _fleet_unit_costs(self, company, held):
        await self.fetch_related("product")
        if not self.product or not self.product.track_inventory:
            return await super()._fleet_unit_costs(company, held)
        # The units the business owns, as rental counts them for availability: on-hand
        # (shelf + On Rent) when the fleet is managed in the warehouse, else Units for Rent.
        owned = int(round(
            await get_model("RentalReservation").get_total_rentable(self, company=company)
        ))
        missing = owned - held
        if missing <= 0:
            return []
        valued = min(await self._valued_units(company), missing)
        costs = []
        if valued:
            total = round(sum(v for _l, _q, v in await self._stock_conversion(company, valued)), 2)
            per = round(total / valued, 2)
            for i in range(valued):
                costs.append((round(total - per * (valued - 1), 2) if i == valued - 1 else per, True))
        if missing > valued:
            await company.fetch_related("currency")
            cost = await self.get_cost_price_in(company.currency, company.id)
            costs += [(cost, False)] * (missing - valued)
        return costs

    async def _capitalize_fleet(self, company, assets, from_stock_value):
        await super()._capitalize_fleet(company, assets, from_stock_value)
        await self._link_fleet_serials(company, assets)
        if not from_stock_value:
            return
        CostLayer = get_model("CostLayer")
        # The same units `_fleet_unit_costs` priced from stock: the valued ones, up to one per
        # asset just created — nothing has moved in between, so the takes are the same.
        units = min(await self._valued_units(company), len(assets))
        taken = await self._stock_conversion(company, units)
        with elevate():
            await company.fetch_related("currency")
            for layer, take, value in taken:
                await CostLayer.write_remaining(
                    layer, round(layer.remaining_qty - take, 4), value=round(layer.remaining_value - value, 2)
                )
            # The subledger records the value leaving, so Σ layer value still equals the GL.
            await taken[0][0].fetch_related("location")
            await CostLayer.create(
                product_variant=self,
                location=taken[0][0].location,
                quantity=0.0,
                remaining_qty=0.0,
                unit_cost=-from_stock_value,
                move_type="Adjustment",
                company=company,
                currency=company.currency,
                origin="Converted to rental fleet assets",
            )
            if await CostLayer._is_perpetual(company.id):
                _product, _category, valuation = await CostLayer._category_accounts(self, company.id)
                await assets[0].fetch_related("asset_account")
                label = t("Rental fleet capitalized: {item}", item=self.name)
                await CostLayer.post_inventory_entry(
                    company=company,
                    journal=await CostLayer._resolve_inventory_journal(company.id),
                    date=date.today(),
                    reference=label,
                    lines=[
                        {"account": assets[0].asset_account, "debit": from_stock_value, "credit": 0.0, "label": label},
                        {"account": valuation, "debit": 0.0, "credit": from_stock_value, "label": label},
                    ],
                )
