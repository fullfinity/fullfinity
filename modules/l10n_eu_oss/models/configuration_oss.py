# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationOss(Model):
    __inherit__ = "Configuration"

    # Per company, not per database: registering for the One-Stop Shop is one business's
    # decision — a group with an EU subsidiary under the €10,000 threshold and another
    # above it charges two different ways from one install.
    eu_oss_registered = Boolean(
        default=False,
        description="Registered for the One-Stop Shop",
        hint="Charge consumers in other EU countries their own country's VAT, and report it "
        "on the quarterly OSS return",
        company_scoped=True, groups=["invoicing_admin"],
    )

    async def action_save(self):
        """Apply the company's One-Stop Shop registration when the settings are saved.

        Registering creates the company's destination taxes and one tax rule per other
        member state; saving again while registered tops them up (a rate shipped since, a
        VAT-inclusive price list added since) — that is the documented way to refresh
        them. Deregistering archives the rules, so documents written afterwards are charged
        the company's own VAT again.
        """
        env = env_ctx.get()
        company_id = env.company_id
        registered = bool(self.eu_oss_registered)
        TaxRule = get_model("TaxRule")
        with elevate(), as_company(company_id):
            before = len(await TaxRule.filter(
                company=company_id, charges_destination_vat=True, active=True,
            ).all())
        if registered:
            # Before saving, so a company that cannot register is not left marked as one.
            with elevate():
                active = await TaxRule.register_oss_company(company_id)
        result = await super().action_save()
        if registered and not before:
            return {
                "type": "notify",
                "color": "green",
                "message": t_plural(
                    "Consumers in {count} other EU country are now charged their own VAT.",
                    "Consumers in {count} other EU countries are now charged their own VAT.",
                    count=active,
                ),
            }
        if not registered and before:
            with elevate():
                await TaxRule.deregister_oss_company(company_id)
            return {
                "type": "notify",
                "color": "blue",
                "message": t("Consumers in other EU countries are charged your own VAT again."),
            }
        return result
