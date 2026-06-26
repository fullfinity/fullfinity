from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ConfigurationInvoicing(Model):
    """
    Extends Configuration with invoicing-related settings.
    These defaults are used when setting up product categories and other
    invoicing-related records.
    """

    __inherit__ = "Configuration"

    # Fiscal localization (l10n module)
    fiscal_localization = ManyToOne(
        "Module",
        related_name="config_fiscal_localization",
        description="Fiscal Localization",
        hint="Chart of accounts and tax configuration for this company's country",
        company_scoped=True,
        on_delete="SET NULL",
    )

    # Default accounts for product categories
    default_income_account = ManyToOne(
        "Account",
        related_name="config_default_income",
        description="Default Income Account",
        hint="Default income account for new product categories (e.g., Revenue from Product Sales)",
        company_scoped=True,
        required=True,
        on_delete="SET NULL",
    )
    default_expense_account = ManyToOne(
        "Account",
        related_name="config_default_expense",
        description="Default Expense Account",
        hint="Default expense account for new product categories (e.g., Cost of Goods Sold)",
        company_scoped=True,
        required=True,
        on_delete="SET NULL",
    )
    default_downpayment_account = ManyToOne(
        "Account",
        related_name="config_default_downpayment",
        description="Down Payment Account",
        hint="Liability account holding customer advances (down payments) until the final "
        "invoice nets them off. Typically a Current Liability account.",
        company_scoped=True,
        on_delete="SET NULL",
    )

    # Default payment terms
    default_customer_payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="config_default_customer_terms",
        description="Default Customer Payment Terms",
        hint="Default payment terms for new customer invoices",
        company_scoped=True,
        on_delete="SET NULL",
    )
    default_vendor_payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="config_default_vendor_terms",
        description="Default Vendor Payment Terms",
        hint="Default payment terms for new vendor bills",
        company_scoped=True,
        on_delete="SET NULL",
    )

    # Default taxes
    default_sale_tax = ManyToOne(
        "Tax",
        related_name="config_default_sale_tax",
        description="Default Sale Tax",
        hint="Default tax applied to sales",
        company_scoped=True,
        on_delete="SET NULL",
    )
    default_purchase_tax = ManyToOne(
        "Tax",
        related_name="config_default_purchase_tax",
        description="Default Purchase Tax",
        hint="Default tax applied to purchases",
        company_scoped=True,
        on_delete="SET NULL",
    )

    # Default terms and conditions
    default_terms_conditions = Text(
        description="Default Terms & Conditions",
        hint="Default terms and conditions for new invoices",
        company_scoped=True,
    )

    # Exchange difference accounts (for multi-currency transactions)
    exchange_gain_account = ManyToOne(
        "Account",
        related_name="config_exchange_gain",
        description="Exchange Gain Account",
        hint="Account for recording currency exchange gains",
        company_scoped=True,
        on_delete="SET NULL",
    )
    exchange_loss_account = ManyToOne(
        "Account",
        related_name="config_exchange_loss",
        description="Exchange Loss Account",
        hint="Account for recording currency exchange losses",
        company_scoped=True,
        on_delete="SET NULL",
    )

    async def action_save(self):
        """Override to handle fiscal localization module install/upgrade."""
        env = env_ctx.get()
        companies = env.active_company_ids
        company_id = companies[0] if companies else None
        CompanyConfig = get_model("CompanyConfig")

        # Get previous fiscal_localization value before save
        prev_localization_id = await CompanyConfig.get_value("fiscal_localization", company_id)

        # Get new value
        new_localization_id = self._data.get("fiscal_localization_id")
        if new_localization_id is None:
            val = self.fiscal_localization
            if val is not None:
                new_localization_id = val.id

        # Call parent save
        result = await super().action_save()

        # Handle fiscal localization module install/upgrade
        if new_localization_id and new_localization_id != prev_localization_id:
            await self._handle_fiscal_localization_change(new_localization_id)

        return result

    async def _handle_fiscal_localization_change(self, module_id):
        """Install or upgrade the selected fiscal localization module."""
        Module = get_model("Module")
        module = await Module.filter(id=module_id).first()
        if not module:
            return

        with elevate():
            if module.state != "Installed":
                await module.immediate_install()
            else:
                await module.immediate_update()
