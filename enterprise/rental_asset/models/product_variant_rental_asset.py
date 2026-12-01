# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import date


class ProductVariantRentalAsset(Model):
    """A rental item's fleet, as fixed assets."""

    __inherit__ = "ProductVariant"

    fleet_asset_count = Integer(
        aggregate=Count("fleet_assets", filter=Q(disposal_entry__isnull=True)),
        store=False,
        description="Fleet Assets",
    )

    async def action_view_fleet_assets(self):
        return await get_action(
            identifier="asset_action",
            global_filter=f"Q(rental_variant__eq={self.id})",
            # These ids ARE the answer — not a narrowing of the menu's own filter.
            replace_filter=True,
        )

    async def _fleet_unit_costs(self, company, held):
        """[(cost, from_stock)] — one entry per owned unit that has no asset yet, ``held``
        units already having one. Here the units are the item's Units for Rent, each at the
        item's cost; ``from_stock`` says the cost is value moved out of inventory (never, here
        — a bridge that knows the warehouse answers that)."""
        missing = int(round(self.rental_quantity)) - held
        if missing <= 0:
            return []
        await company.fetch_related("currency")
        cost = await self.get_cost_price_in(company.currency, company.id)
        return [(cost, False)] * missing

    async def _capitalize_fleet(self, company, assets, from_stock_value):
        """Seam run after the fleet's assets are created: ``from_stock_value`` (company
        currency) of their cost came out of valued stock, and has to leave inventory as it
        enters fixed assets. Nothing to move here."""
        return

    async def action_register_fleet_assets(self):
        """Create a draft fixed asset for every owned unit that has none.

        Each starts at the unit's cost — the value it already carries in stock when it is
        converted from valued inventory, else the item's cost — acquired today, with the asset
        module's own accounts and journal (the fixed-asset, accumulated-depreciation and
        depreciation-expense roles, the company's Miscellaneous journal) and the standard
        method. Value converted from stock moves out of inventory in the same step, so it is
        carried once. They are drafts: set the acquisition date and useful life each unit
        really has, then confirm to build the board that depreciates it."""
        if not self.product_id:
            raise UserError("Save the product before registering its fleet.")
        Asset = get_model("Asset")
        Account = get_model("Account")
        # The company being acted for — its fleet, its books. (Blank only with no user and
        # no `as_company` in force, where the acting user's own company is the answer.)
        company_id = env_ctx.get().company_id
        company = (
            await get_model("Company").filter(id=company_id).first()
            if company_id else await get_user_company(self)
        )
        if not company:
            raise UserError("Choose the company whose fleet to register.")
        held = await Asset.filter(
            rental_variant=self.id, company=company.id, disposal_entry__isnull=True
        ).count()
        costs = await self._fleet_unit_costs(company, held)
        if not costs:
            return {
                "type": "notify",
                "color": "orange",
                "message": t("Every unit of {item} already has a fixed asset.", item=self.name),
            }
        await company.fetch_related("currency")
        accounts = {
            "asset_account": await Account.resolve_role("fixed_asset", company_id=company.id, required=True),
            "depreciation_account": await Account.resolve_role(
                "accumulated_depreciation", company_id=company.id, required=True
            ),
            "expense_account": await Account.resolve_role(
                "depreciation_expense", company_id=company.id, required=True
            ),
        }
        journal = await get_model("Journal").resolve_default(company.id, "Miscellaneous")
        assets = []
        for n, (cost, _from_stock) in enumerate(costs, start=held + 1):
            assets.append(
                (await Asset.create(
                    name=f"{self.name} #{n}",
                    rental_variant=self.id,
                    original_value=cost,
                    acquisition_date=date.today(),
                    company=company,
                    currency=company.currency,
                    journal=journal,
                    **accounts,
                ))[0]
            )
        from_stock_value = round(sum(cost for cost, from_stock in costs if from_stock), 2)
        await self._capitalize_fleet(company, assets, from_stock_value)
        return await self.action_view_fleet_assets()
