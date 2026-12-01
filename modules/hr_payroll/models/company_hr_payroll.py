# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CompanyHrPayroll(Model):
    """Extend Company to adopt the matching payroll localization per company."""

    __inherit__ = "Company"

    async def create(cls, records):
        """A company created with a country set adopts its payroll pack right away."""
        result = await super().create(records)

        for company in result:
            await cls.adopt_country_payroll_localization(company)

        return result

    async def update(cls, records, **vals):
        """Adopt the payroll pack when a company's country is FILLED IN later.

        A company is very often created with no country and the country set afterwards, so
        hooking creation alone would leave it without a payroll localization forever.
        """
        result = await super().update(records, **vals)

        if "country" in vals and vals.get("country"):
            for company in records:
                await cls.adopt_country_payroll_localization(company)

        return result

    async def adopt_installed_modules(cls, identifiers):
        """A country's payroll package installed by any route — from Apps too — is adopted
        by every company in that country that has none yet. A company already on a package
        is never moved, and a company in another country never gets it."""
        await super().adopt_installed_modules(identifiers)
        # Only a localization can be one; which package each company takes is
        # decided by the country match itself, so the naming is stated once, there.
        if not any(identifier.startswith("l10n_") for identifier in identifiers):
            return
        for company in await cls.filter().order_by("id ASC").all():
            await cls.adopt_country_payroll_localization(company)

    async def adopt_country_payroll_localization(cls, company, allow_install=False):
        """Adopt the `l10n_<cc>_payroll` pack matching `company`'s country — a DEFAULT.

        Mirrors `Configuration.adopt_country_localization` for the fiscal pack, including
        why it is shaped this way: it returns immediately when the company already has a
        `payroll_localization`, so a deliberate pick is never rewritten and re-runs are
        no-ops; and only the install path may install a module, so editing a company never
        triggers a DB-wide install as a side effect.

        Not every country ships a payroll pack — a missing one is a no-op, not an error.
        """
        import pycountry

        if not company:
            return
        CompanyConfig = get_model("CompanyConfig")
        if await CompanyConfig.get_value("payroll_localization", company.id):
            return

        await company.fetch_related("country")
        if not company.country or not company.country.code:
            return

        # Country.code stores alpha_3 ("USA", "GBR"); pack folders use alpha_2.
        py_country = pycountry.countries.get(alpha_3=company.country.code)
        if not py_country:
            return

        # Match by exact identifier (a stable handle) — `l10n_<alpha2>_payroll` is
        # unambiguous, unlike a path suffix which also matches sibling packs.
        l10n_identifier = f"l10n_{py_country.alpha_2.lower()}_payroll"
        module = await get_model("Module").filter(identifier=l10n_identifier).first()
        if not module:
            return
        if module.state != "Installed" and not allow_install:
            return

        with elevate():
            if module.state != "Installed":
                logger.info("Auto-installing payroll localization module: %s", module.name)
                await module.immediate_install()
            # Surfaced in the Payroll Configuration tab.
            await CompanyConfig.set_value("payroll_localization", module.id, company.id)
