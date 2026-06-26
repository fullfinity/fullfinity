from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.models import elevate


class ConfigurationHrPayrollLocalization(Model):
    """Per-company payroll localization — the same install-on-select pattern as the
    fiscal (chart-of-accounts) localization. Selecting a country pack and saving
    installs the l10n_*_payroll module, which loads that country's salary structure
    (and any tax-bracket tables)."""

    __inherit__ = "Configuration"

    payroll_localization = ManyToOne(
        "Module",
        related_name="config_payroll_localization",
        company_scoped=True,
        on_delete="SET NULL",
        description="Payroll Localization",
        hint="Country payroll package (salary structure + tax tables) for this company.",
    )

    async def action_save(self):
        env = env_ctx.get()
        companies = env.active_company_ids
        company_id = companies[0] if companies else None
        CompanyConfig = get_model("CompanyConfig")
        prev = await CompanyConfig.get_value("payroll_localization", company_id)
        new = self._data.get("payroll_localization_id")
        if new is None and self.payroll_localization is not None:
            new = self.payroll_localization.id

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
        return result
