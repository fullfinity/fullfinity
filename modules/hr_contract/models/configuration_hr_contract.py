# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationHrContract(Model):
    """Which currency a company's payroll is worked out in.

    Payroll is computed in ONE currency and converted at the edges: a contract's pay goes in
    at the period's rate, the net comes out in the contract's currency. Everything in
    between — a salary structure's amounts, a tax bracket table's bands, a number inside a
    formula — carries no currency of its own and is read in this one. They are the law of
    a country written in its money, so this is that country's currency, not the books'.
    """

    __inherit__ = "Configuration"

    payroll_currency = ManyToOne(
        "Currency",
        related_name="config_payroll_currency",
        company_scoped=True,
        # Payroll Manager implies Contract Manager, which owns the salary structures whose
        # amounts are read in this currency.
        groups=["contract_manager"],
        on_delete="SET NULL",
        description="Payroll Currency",
        hint="The currency payslips are worked out and filed in. Salary structures, tax "
        "brackets and amounts in formulas are read in it; a contract paying in another "
        "currency is converted at each pay period's rate.",
        filter="Q(active=True)",
        # A RESOLVER: blank means "the country's currency", so the form shows which one that
        # is and clearing the picker goes back to it.
        default=lambda self: self._default_payroll_currency(),
    )

    async def _default_payroll_currency(self):
        """The currency of the company's country, when it is in use — tax law is written in
        it; otherwise the company's own currency."""
        company = await get_model("Company").filter(id=env_ctx.get().company_id).first()
        if not company:
            return None
        await company.fetch_related("country", "country__currency", "currency")
        local = company.country.currency if company.country else None
        if local is not None and local.active:
            return local
        return company.currency
