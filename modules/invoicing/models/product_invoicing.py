# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ProductInvoicing(Model):
    """Extends Product with tax fields for invoicing."""

    __inherit__ = "Product"

    sale_taxes = ManyToMany(
        "Tax",
        related_name="products_sale",
        through="FkProductSaleTax",
        description="Customer Taxes",
        hint="Default taxes applied when selling this product",
        filter="Q(applies_on__in=['Sale', 'Both'])",
    )
    purchase_taxes = ManyToMany(
        "Tax",
        related_name="products_purchase",
        through="FkProductPurchaseTax",
        description="Vendor Taxes",
        hint="Default taxes applied when purchasing this product",
        filter="Q(applies_on__in=['Purchase', 'Both'])",
    )

    async def _default_get(cls, context=None):
        """Set default taxes from company config."""
        defaults = await super()._default_get(context)

        env = env_ctx.get()
        CompanyConfig = get_model("CompanyConfig")
        Tax = get_model("Tax")

        company_id = env.default_company_id

        default_sale_tax_id = await CompanyConfig.get_value("default_sale_tax", company_id)
        default_purchase_tax_id = await CompanyConfig.get_value("default_purchase_tax", company_id)

        # Command notation, not a bare list of records. A bare list was accepted here, shown
        # on the new-product form, and then dropped on save — so the configured default tax
        # appeared to apply and never reached the join table. `link` because this is a
        # starting value the user may add to, not a set that replaces what they picked.
        if default_sale_tax_id:
            tax = await Tax.filter(id=default_sale_tax_id).first()
            if tax:
                defaults["sale_taxes"] = [["link", [tax.id]]]

        if default_purchase_tax_id:
            tax = await Tax.filter(id=default_purchase_tax_id).first()
            if tax:
                defaults["purchase_taxes"] = [["link", [tax.id]]]

        return defaults
