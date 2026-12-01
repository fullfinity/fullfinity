# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.models import elevate
from fullfinity.modules.core.models._client_actions import app_reload


class ConfigurationHrPayrollLocalization(Model):
    """Per-company payroll localization — the same install-on-select pattern as the
    fiscal (chart-of-accounts) localization. Selecting a country pack and saving
    installs the l10n_*_payroll module, which loads that country's salary structure
    (and any tax-bracket tables)."""

    __inherit__ = "Configuration"

    payroll_localization = ManyToOne(
        "Module",
        related_name="config_payroll_localization",
        company_scoped=True, groups=["payroll_manager"],
        on_delete="SET NULL",
        description="Payroll Localization",
        hint="Country payroll package (salary structure + tax tables) for this company.",
        filter="Q(category__identifier='module_category_localization') & Q(identifier__icontains='payroll')",
    )

    async def action_save(self):
        env = env_ctx.get()
        # Current company for company_scoped config = the user's default company
        # (env.company_id), matching where base Configuration reads/writes it.
        company_id = env.company_id
        CompanyConfig = get_model("CompanyConfig")
        prev = await CompanyConfig.get_value("payroll_localization", company_id)
        # `<field>_id` IS the accessor for a relation's FK id — it answers whether the
        # value arrived as a bare id or as a record, which is the only reason this used
        # to read the raw row and then fall back to the relation.
        new = self.payroll_localization_id

        result = await super().action_save()

        if new and new != prev:
            Module = get_model("Module")
            module = await Module.filter(id=new).first()
            if module:
                with elevate():
                    if module.state != "Installed":
                        await module.immediate_install()
                    else:
                        await module.immediate_update()
                # Applying a localization installs or updates a module, which changes the
                # models, views and menus this client is holding. Refetching the settings
                # form isn't enough — it has to boot again.
                return app_reload(t("{name} has been applied.", name=module.name))
        return result
