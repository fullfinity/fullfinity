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
            if company.currency:
                # Create default pricelist with company's currency
                await Pricelist.create(
                    name="Default Pricelist",
                    currency=company.currency,
                    company=company,
                    sequence=1,
                )

        return result
