# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *

from .product_category_inventory import _costing_switch_ctx

# The three costing policies, and which of them restate what stock is worth.
#
# FIFO and Average both carry stock at what was actually paid for it, so moving between
# them is value-preserving: the pool is re-based at its own average and nothing changes
# hands. Standard carries stock at a cost the user sets, so moving to or from it restates
# the balance sheet — that difference is a real gain or loss and needs an entry.
_ACTUAL_COST_METHODS = ("FIFO", "Average")


class CostingMethodWizard(Model):
    """Change a product category's costing method on a category that already holds stock.

    A costing method decides two different things: what an issue is valued at, and what the
    stock still on hand is carried at. Flipping the field alone only changes the first, and
    leaves the second answered by a pool built under the old policy — layers whose costs no
    longer sum to the value the GL was posted from. Every read then quietly disagrees with
    the books, with nothing raised anywhere.

    So the switch is an operation, not an edit. Per company holding the category's stock it
    closes each variant's open layers at exactly what they carry, reopens the pool at the
    new method's cost (`CostLayer.rebase_pool`), and posts one journal entry for the
    difference. FIFO ↔ Average nets to zero by construction and posts nothing; to or
    from Standard is a genuine revaluation and posts.

    A category with nothing on hand needs none of this — its ``costing_method`` stays a
    plain editable field, which is the normal case of setting it up before use.
    """

    _transient = True
    _verbose_name = "Change Costing Method"

    category = ManyToOne(
        "ProductCategory",
        related_name="costing_method_wizards",
        required=True,
        on_delete="CASCADE",
        description="Product Category",
    )
    current_method = Selection(
        choices=["Standard", "Average", "FIFO"],
        max_length=20,
        readonly=True,
        description="Current Method",
    )
    new_method = Selection(
        choices=["Standard", "Average", "FIFO"],
        required=True,
        max_length=20,
        description="New Method",
        hint="Standard: the cost you set on each product. "
        "Average: the weighted average of what was paid. "
        "FIFO: first-in, first-out consumption of what was paid.",
    )
    effective_date = Date(
        default=lambda self: company_today(),
        required=True,
        description="Effective Date",
        hint="Dates the closing and reopening layers, and the revaluation entry.",
    )
    company = ManyToOne(
        "Company",
        related_name="costing_method_wizards",
        readonly=True,
        on_delete="CASCADE",
        description="Company",
        default=lambda self: get_user_company(self),
    )
    # The amounts below are in the company's currency — derived, so it cannot be left
    # blank. (When the affected companies do not share one, the view hides the amounts:
    # `mixed_currencies`.)
    currency = ManyToOne(
        "Currency",
        related_name="costing_method_wizards",
        related_field="company__currency",
        store=False,
        readonly=True,
        on_delete="SET NULL",
        description="Currency",
    )
    affected_variants = Integer(
        default=0,
        readonly=True,
        description="Products Affected",
        hint="Products in this category with stock on hand, across every company.",
    )
    value_before = Monetary(
        default=0.0,
        currency_field="currency",
        readonly=True,
        description="Current Value",
    )
    value_after = Monetary(
        default=0.0,
        currency_field="currency",
        readonly=True,
        description="New Value",
    )
    revaluation = Monetary(
        default=0.0,
        currency_field="currency",
        readonly=True,
        description="Revaluation",
        hint="Posted to the inventory adjustment account. Zero when the change preserves "
        "value, which is always the case between FIFO and Average.",
    )
    companies = Integer(
        default=0,
        readonly=True,
        description="Companies Affected",
        hint="Companies holding this category's stock. Each is revalued in its own "
        "currency and reported when you apply.",
    )
    mixed_currencies = Boolean(
        default=False,
        readonly=True,
        description="Mixed Currencies",
        hint="The affected companies do not share a currency, so there is no single total "
        "to show. Each company's revaluation is reported when you apply.",
    )
    # Standard costing carries stock at the cost set on the product. A product that never
    # had one set would be written down to nothing — silently, and by a wizard whose stated
    # job was to change a policy. Named here so the form can say so before anything happens.
    missing_standard_cost = Char(
        max_length=500,
        readonly=True,
        description="Products With No Cost Set",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        context = context or {}

        category_id = context.get("active_id") or context.get("default_category")
        if not category_id:
            return defaults

        ProductCategory = get_model("ProductCategory")
        category = await ProductCategory.filter(id=category_id).first()
        if not category:
            return defaults

        defaults["category"] = category
        defaults["current_method"] = category.costing_method or "Standard"
        # Opens on the method already in force: the wizard is a place to consider a change,
        # and a picker that arrives having already chosen something else is a suggestion.
        defaults["new_method"] = category.costing_method or "Standard"
        defaults["effective_date"] = await company_today(defaults.get("company"))
        defaults.update(await cls._impact(category, defaults["new_method"]))
        return defaults

    @Model.ui_effect("new_method")
    async def on_new_method_change(self):
        """Re-price the preview against the method now selected."""
        await self.fetch_related("category")
        if not self.category:
            return
        impact = await self._impact(self.category, self.new_method)
        self.affected_variants = impact["affected_variants"]
        self.value_before = impact["value_before"]
        self.value_after = impact["value_after"]
        self.revaluation = impact["revaluation"]
        self.companies = impact["companies"]
        self.mixed_currencies = impact["mixed_currencies"]
        self.missing_standard_cost = impact["missing_standard_cost"]

    async def _impact(cls, category, new_method):
        """What applying ``new_method`` to ``category`` would do, without doing any of it.

        Every company holding the category's stock is included — the costing method is one
        setting for the whole group, so a preview showing only the company you happen to be
        in would understate what Apply does. Inventory converts nothing, so the totals are
        only meaningful when every affected company shares a currency; when they do not,
        the figures are withheld and reported per company on apply.
        """
        per_company = await cls._pools(category, new_method)

        affected = {variant_id for (variant_id, _company_id) in per_company}
        company_ids = {
            company_id for (_variant_id, company_id) in per_company if company_id
        }
        currencies = await cls._currencies(company_ids)

        no_cost = sorted(row["name"] for row in per_company.values() if row["missing_cost"])
        impact = {
            "affected_variants": len(affected),
            "companies": len(company_ids),
            "mixed_currencies": len(currencies) > 1,
            "value_before": 0.0,
            "value_after": 0.0,
            "revaluation": 0.0,
            "missing_standard_cost": summarize_list(no_cost) if no_cost else None,
        }
        if len(currencies) > 1:
            return impact

        before = round(sum(row["carried"] for row in per_company.values()), 2)
        after = round(
            sum(
                row["carried"] if row["new_unit"] is None else round(row["new_unit"] * row["pool"], 2)
                for row in per_company.values()
            ),
            2,
        )
        impact["value_before"] = before
        impact["value_after"] = after
        impact["revaluation"] = round(after - before, 2)
        return impact

    async def _currencies(cls, company_ids):
        """The distinct currencies the affected companies keep their books in."""
        if not company_ids:
            return set()
        companies = (
            await get_model("Company")
            .filter(id__in=sorted(company_ids))
            .prefetch_related("currency")
            .all()
        )
        return {company.currency.id for company in companies if company.currency}

    async def _pools(cls, category, new_method):
        """Every (variant, company) pool this category holds, priced under ``new_method``.

        One grouped query over the open layers, then one read of the affected variants —
        never a query per variant, however many the category has.

        ``carried`` is what the stock on hand is carried at — Σ remaining value of the open
        layers, the figure `CostLayer.rebase_pool` closes — not the netted ledger, which
        under Standard still counts an issue of stock that predates every layer.
        ``new_unit`` is the cost the pool reopens at: the standard for Standard, None for
        FIFO/Average (each place the stock sits reopens at the value it carried).
        """
        CostLayer = get_model("CostLayer")
        rows = (
            await CostLayer.filter(product_variant__product__category=category, remaining_qty__gt=0)
            .order_by()
            .annotate(carried=Sum("remaining_value"), pool=Sum("remaining_qty"))
            .group_by("product_variant__id", "company__id")
            .all()
        )
        # Only pools with stock still in them are affected — a variant whose layers all
        # net to nothing has nothing to re-base and nothing to revalue.
        live = {
            (row["product_variant__id"], row["company__id"]): {
                "carried": float(row.get("carried") or 0.0),
                "pool": float(row.get("pool") or 0.0),
            }
            for row in rows
            if float(row.get("pool") or 0.0) > 0
        }
        if not live:
            return {}

        ProductVariant = get_model("ProductVariant")
        variants = {
            variant.id: variant
            for variant in await ProductVariant.filter(
                id__in=sorted({variant_id for (variant_id, _) in live})
            )
            .prefetch_related("product")
            .all()
        }

        for (variant_id, company_id), row in live.items():
            variant = variants.get(variant_id)
            row["variant"] = variant
            row["name"] = variant.name if variant else ""
            row["missing_cost"] = False
            if new_method in _ACTUAL_COST_METHODS:
                # Value-preserving by construction: each place the stock sits is re-based
                # at exactly what it was already carried at.
                row["new_unit"] = None
                continue

            # The seed the product module resolves for Standard costing: the variant's own
            # cost, else the product's. Read directly rather than through `get_cost_price`,
            # which answers for the method in force NOW, not the one being switched to —
            # and read for the company whose stock this pool is, because a product's
            # `cost_price` is company-scoped and each company sets its own standard.
            with as_company(company_id):
                seed = 0.0
                if variant:
                    # Read afresh as that company: a company-scoped value comes off a record
                    # as the company in force when it was loaded.
                    own = await get_model("ProductVariant").filter(id=variant.id).first()
                    seed = await own.seed_cost()
            row["new_unit"] = round(float(seed or 0.0), 4)
            row["missing_cost"] = not seed
        return live

    async def action_confirm(self):
        """Re-base every pool, post the revaluations, then change the method."""
        await self.fetch_related("category")
        category = self.category
        if not category:
            raise UserError("No product category selected.")

        current = category.costing_method or "Standard"
        if not self.new_method:
            raise UserError("Choose the costing method to change to.")
        if self.new_method == current:
            raise UserError(
                t(
                    "'{category}' already uses {method} costing.",
                    category=category.name,
                    method=current,
                )
            )

        per_company = await self._pools(category, self.new_method)

        # Refuse rather than write stock down to nothing. Standard carries stock at the cost
        # set on the product, so a product that has never had one would be expensed in full
        # by a wizard the user opened to change a policy.
        no_cost = sorted(row["name"] for row in per_company.values() if row["missing_cost"])
        if no_cost:
            raise UserError(
                t(
                    "Standard costing values stock at the cost set on each product, and "
                    "these have none — applying it would write their stock off entirely. "
                    "Set a cost on them first: {products}",
                    products=summarize_list(no_cost),
                )
            )

        effective = self.effective_date or await company_today(self.company_id)
        origin = t("Costing method: {old} → {new}", old=current, new=self.new_method)

        Company = get_model("Company")
        CostLayer = get_model("CostLayer")

        # Group the work by company: a revaluation is one company's gain or loss, in one
        # company's currency, posted to one company's accounts.
        by_company = {}
        for (_variant_id, company_id), row in per_company.items():
            by_company.setdefault(company_id, []).append(row)

        posted = []
        for company_id, rows in sorted(by_company.items(), key=lambda item: item[0] or 0):
            # Act for the company whose books these are — its accounts, its currency, its
            # company-scoped settings — not for whichever one the user happens to be in.
            # The company record is read inside too, so isolation resolves it the same way.
            with as_company(company_id):
                company = (
                    await Company.filter(id=company_id).first() if company_id else None
                )
                # The effective day begins at THIS company's midnight — an instant, not UTC's.
                valuation_date = await company_day_start(effective, company_id)
                entries = []
                for row in rows:
                    variant = row["variant"]
                    if not variant:
                        continue
                    _qty, _carried, delta = await CostLayer.rebase_pool(
                        variant,
                        company,
                        row["new_unit"],
                        valuation_date,
                        origin=origin,
                    )
                    if delta:
                        await variant.fetch_related("product")
                        entries.append({"product": variant.product, "amount": delta})

                if entries and company:
                    await CostLayer.post_revaluation_entry(
                        company=company,
                        date=effective,
                        reference=origin,
                        narration=t(
                            "Inventory revaluation on changing '{category}' from {old} to "
                            "{new} costing.",
                            category=category.name,
                            old=current,
                            new=self.new_method,
                        ),
                        entries=entries,
                    )
                    total = round(sum(entry["amount"] for entry in entries), 2)
                    posted.append((company.name, total))

        # The guard on ProductCategory.update exists to stop exactly this write happening
        # without the re-basing above. Having done it, say so.
        token = _costing_switch_ctx.set(True)
        try:
            await category.update(costing_method=self.new_method)
        finally:
            _costing_switch_ctx.reset(token)

        variants = len({variant_id for (variant_id, _) in per_company})
        if not variants:
            message = t(
                "'{category}' now uses {method} costing. It held no stock, so nothing was "
                "revalued.",
                category=category.name,
                method=self.new_method,
            )
        elif not posted:
            message = t_plural(
                "'{category}' now uses {method} costing. {count} product re-based at its "
                "existing value — no revaluation was needed.",
                "'{category}' now uses {method} costing. {count} products re-based at their "
                "existing value — no revaluation was needed.",
                count=variants,
                category=category.name,
                method=self.new_method,
            )
        else:
            message = t_plural(
                "'{category}' now uses {method} costing. {count} product re-based, "
                "revaluing {amounts}.",
                "'{category}' now uses {method} costing. {count} products re-based, "
                "revaluing {amounts}.",
                count=variants,
                category=category.name,
                method=self.new_method,
                amounts=summarize_list(
                    f"{name}: {total:+,.2f}" for name, total in posted
                ),
            )

        return {
            "type": "close",
            "reload": True,
            "notify": message,
            "color": "orange" if posted else "green",
        }
