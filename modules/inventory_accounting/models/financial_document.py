# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class FinancialDocumentInventoryAccounting(Model):
    """Anglo-Saxon vendor-bill posting for stockable goods.

    Under perpetual inventory, a goods receipt already debited Stock Valuation and
    credited the GRNI (GR/IR) clearing account. The vendor bill must then
    clear GR/IR rather than hit an expense account. Just before posting a vendor
    bill we retarget each stockable line's account to its category's
    ``grni_account`` so the standard posting produces Dr GR/IR - Cr Payables.

    Any timing/price difference between receipt cost and bill price remains in the
    GR/IR clearing account, which is reconciled there (standard GR/IR behavior).
    Non-stockable lines (services, expenses) are untouched. Inert unless the
    company has ``perpetual_inventory`` enabled.
    """

    __inherit__ = "FinancialDocument"

    async def post(self):
        await self._retarget_grni_accounts()
        return await super().post()

    async def _retarget_grni_accounts(self):
        if self.type not in ("Vendor Bill", "Debit Note"):
            return

        await self.fetch_related("company")
        company_id = self.company.id if self.company else None
        if not company_id:
            return
        perpetual = await get_model("CompanyConfig").get_value("perpetual_inventory", company_id, default=False)
        if not perpetual:
            return

        Account = get_model("Account")
        await self.fetch_related("lines", "lines__product")
        for line in self.lines or []:
            variant = line.product
            if not variant:
                continue
            await variant.fetch_related("product")
            product = variant.product
            if not product or not product.track_inventory or product.is_kit:
                continue  # only stockable goods flow through GR/IR
            # Read as the bill's company: the category's accounts are each company's own.
            category = await get_model("CostLayer").posting_category(product.category_id, company_id)
            if not category or category.inventory_valuation == "Quantity Only":
                # A quantity-only item was never valued on receipt, so nothing sits on GR/IR
                # for its bill to clear: the bill books to the line's own account (for fleet
                # equipment, the fixed-asset account it is capitalized in).
                continue
            # The category account is an optional OVERRIDE. When it's blank (the default
            # on a fresh install), resolve the GR/IR role instead of silently leaving the
            # line on its expense account — exactly as the receipt posting and the variance
            # engine resolve it. Skipping the retarget here stranded the receipt's GR/IR
            # credit (never cleared by the bill) and overstated the expense/COGS account.
            grni = category.grni_account or await Account.resolve_role("grni", company_id=company_id)
            if grni:
                await line.update(account=grni)
