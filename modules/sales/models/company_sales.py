# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class CompanySales(Model):
    """Extend Company to create default pricelist on creation."""

    __inherit__ = "Company"

    async def create(cls, records):
        """Create default pricelist when company is created."""
        result = await super().create(records)

        env = env_ctx.get()
        Pricelist = get_model("Pricelist")

        for company in result:
            await company.fetch_related("currency")
            if not company.currency:
                continue
            # Guard, scoped to the company just created. Two reasons it needs both:
            #
            #   - without the guard this creates a pricelist every time it runs, and a live
            #     database shows the result: one company with two identical "Default
            #     Pricelist" rows
            #   - without the scope the guard cannot see them. A new company is not in the
            #     creator's company selection, so the read is filtered to nothing while the
            #     create — an INSERT — is filtered by nothing, which is exactly how the
            #     duplicates got there.
            with as_company(company.id):
                if await Pricelist.filter(company__id=company.id).exists():
                    continue
                await Pricelist.create(
                    name="Default Pricelist",
                    currency=company.currency,
                    company=company,
                    sequence=1,
                )

        return result
