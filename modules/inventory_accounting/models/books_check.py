# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class BooksCheckInventoryAccounting(Model):
    """Stock valuation: the cost ledger and the general ledger tell the same story.

    Under automated (perpetual) valuation every value movement — receipt, delivery,
    adjustment, landed cost, bill price variance, revaluation — writes a cost layer AND
    posts the same amount to the stock valuation account. So, per company, Σ layer value
    equals the posted balance of the stock valuation account(s). (The same definitions as
    `ValuationAuditBase._sub`/`_gl` in this module's tests.)
    """

    __inherit__ = "BooksCheck"

    async def checks(cls, company):
        found = await super().checks(company)
        found += await cls._check_stock_valuation(company)
        return found

    async def _check_stock_valuation(cls, company):
        perpetual = await get_model("CompanyConfig").get_value("perpetual_inventory", company.id, default=False)
        if not perpetual:
            return []  # cost-ledger only: nothing is posted, so there is nothing to agree with
        account_ids = await cls._stock_valuation_account_ids(company)
        layers = await get_model("CostLayer").filter(company=company.id).sum("total_cost")
        return cls.compare(
            company, t("Stock valuation agrees with the ledger"), company.name,
            t("Cost layers"), layers,
            t("Stock valuation accounts"), await cls.account_balance(company, account_ids),
            "Account", sorted(account_ids),
        )

    async def _stock_valuation_account_ids(cls, company):
        """Every account stock is valued on in `company`: each category's own, plus the
        `stock_valuation` role a category without one falls back to (exactly the
        resolution `CostLayer._category_accounts` posts with)."""
        # Each category's account FOR THIS COMPANY: the field is company-scoped.
        with as_company(company.id):
            ids = set(
                await get_model("ProductCategory")
                .filter(stock_valuation_account__isnull=False)
                .include_archived()
                .values_list("stock_valuation_account__id", flat=True)
                .all()
            )
        role = await get_model("Account").resolve_role("stock_valuation", company_id=company.id, required=False)
        if role is not None:
            ids.add(role.id)
        return ids
